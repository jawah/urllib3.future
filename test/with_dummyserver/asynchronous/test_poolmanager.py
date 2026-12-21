from __future__ import annotations

import asyncio
import gc
import gzip
import socket
import weakref
import typing
from types import SimpleNamespace

from test import LONG_TIMEOUT
from test.traffic_police_helpers import ObservedAsyncPolice
from test.with_dummyserver.conftest import HTTP2Peer

import pytest

from dummyserver.server import DEFAULT_CA, HAS_IPV6
from dummyserver.testcase import HTTPDummyServerTestCase, IPv6HTTPDummyServerTestCase
from urllib3 import AsyncHTTPResponse, HTTPHeaderDict, HttpVersion
from urllib3._async.poolmanager import AsyncPoolManager
from urllib3.connectionpool import port_by_scheme
from urllib3.exceptions import (
    ConnectTimeoutError,
    MaxRetryError,
    ProtocolError,
    URLSchemeUnknown,
)
from urllib3.util.retry import Retry


@pytest.mark.asyncio
class TestAsyncPoolManager(HTTPDummyServerTestCase):
    @classmethod
    def setup_class(cls) -> None:
        super().setup_class()
        cls.base_url = f"http://{cls.host}:{cls.port}"
        cls.base_url_alt = f"http://{cls.host_alt}:{cls.port}"

    @pytest.mark.parametrize("finish", ["read", "close", "drain"])
    async def test_stream_completion_wakes_pool_eviction(self, finish: str) -> None:
        async with AsyncPoolManager(
            num_pools=1,
            maxsize=2,
            timeout=5,
            retries=False,
            background_watch_delay=None,
        ) as manager:
            police = ObservedAsyncPolice(maxsize=1, concurrency=True)
            manager.pools = police
            first = await manager.request("GET", self.base_url, preload_content=False)
            neighbour = await manager.request(
                "GET", self.base_url, preload_content=False
            )
            waiting = asyncio.create_task(manager.request("GET", self.base_url_alt))
            try:
                signal = await asyncio.wait_for(police.queued.get(), 5)
                assert await first.read() == b"Dummy server!"
                # One response still needs this pool; it cannot be evicted yet.
                assert not signal.event.is_set()
                if finish == "read":
                    assert await neighbour.read() == b"Dummy server!"
                elif finish == "close":
                    await neighbour.close()
                else:
                    await neighbour.drain_conn()
                response = await asyncio.wait_for(waiting, 5)
                assert await response.data == b"Dummy server!"
                assert not police._signals._priority_signals
            finally:
                await first.close()
                await neighbour.close()
                waiting.cancel()
                await asyncio.gather(waiting, return_exceptions=True)

    @pytest.mark.parametrize("http2_peer", ["body-eof"], indirect=True)
    async def test_failed_body_read_wakes_pool_eviction(
        self, http2_peer: HTTP2Peer
    ) -> None:
        async with AsyncPoolManager(
            num_pools=1,
            ca_certs=DEFAULT_CA,
            disabled_svn={HttpVersion.h3},
            timeout=5,
            retries=False,
            background_watch_delay=None,
        ) as manager:
            police = ObservedAsyncPolice(maxsize=1, concurrency=True)
            manager.pools = police
            first = await manager.request(
                "GET",
                f"https://localhost:{http2_peer.port}/",
                preload_content=False,
            )
            waiting = asyncio.create_task(manager.request("GET", self.base_url))
            try:
                await asyncio.wait_for(police.queued.get(), 5)
                with pytest.raises(ProtocolError):
                    await first.read()
                response = await asyncio.wait_for(waiting, 5)
                assert await response.data == b"Dummy server!"
            finally:
                await first.close()
                waiting.cancel()
                await asyncio.gather(waiting, return_exceptions=True)

    async def test_failed_request_releases_manager_hold(self) -> None:
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            url = f"http://127.0.0.1:{reserved.getsockname()[1]}/"
            async with AsyncPoolManager(
                num_pools=1,
                timeout=5,
                retries=False,
                background_watch_delay=None,
            ) as manager:
                failed = asyncio.create_task(manager.request("GET", url))
                # macOS may time out instead of refusing (NewConnectionError,
                # a ConnectTimeoutError subclass). Let the socket deadline win.
                with pytest.raises(ConnectTimeoutError):
                    await asyncio.wait_for(failed, 10)
                assert not manager.pools._cursors
                assert (await manager.request("GET", self.base_url)).status == 200

    @pytest.mark.parametrize("preload", [False, True])
    async def test_finished_request_tasks_are_reclaimed(self, preload: bool) -> None:
        async with AsyncPoolManager(
            timeout=5,
            retries=False,
            background_watch_delay=None,
        ) as manager:

            async def request() -> None:
                response = await manager.request(
                    "GET",
                    self.base_url,
                    preload_content=preload,
                )
                assert await response.data == b"Dummy server!"

            references = []
            for _ in range(3):
                task = asyncio.create_task(request())
                references.append(weakref.ref(task))
                await task
            del task
            # Let the loop discard its last task-wakeup handle before collecting.
            await asyncio.sleep(0)
            gc.collect()
            assert all(reference() is None for reference in references)

    async def test_resolver_options_recycle_and_http1_fallback(self) -> None:
        from pathlib import Path
        from dummyserver.server import DEFAULT_CA
        from urllib3 import HttpVersion, AsyncHTTPResponse

        ca_data = Path(DEFAULT_CA).read_text()
        async with AsyncPoolManager(
            resolver=["system://default"],
            ca_cert_data=ca_data,
            disabled_svn={HttpVersion.h2, HttpVersion.h3},
            timeout=5,
            retries=False,
        ) as manager:
            for _ in range(2):
                response = await manager.urlopen(
                    "GET", self.base_url + "/", multiplexed=True
                )
                assert isinstance(response, AsyncHTTPResponse)
                assert response.status == 200 and response.version == 11
                assert await response.data == b"Dummy server!"
                assert "PoolManager" in repr(manager)
                with pytest.raises(TypeError, match="ResponsePromise"):
                    await manager.get_response(promise=response)
                assert await manager.get_response() is None
                await manager.clear()
            pool = await manager.connection_from_context(
                {
                    "scheme": "http",
                    "host": self.host,
                    "port": self.port,
                    "strict": True,
                }
            )
            assert (await pool.request("GET", "/", timeout=5)).status == 200

    async def test_pool_factory_uses_manager_defaults(self) -> None:
        from urllib3 import AsyncHTTPConnectionPool

        class DefaultContextManager(AsyncPoolManager):
            def _new_pool(
                self,
                scheme: str,
                host: str,
                port: int,
                request_context: dict[str, typing.Any] | None = None,
            ) -> AsyncHTTPConnectionPool:
                # Custom pool factories may rely on the manager's own defaults.
                return super()._new_pool(scheme, host, port)

        async with DefaultContextManager(timeout=5, retries=False) as manager:
            response = await manager.request("GET", self.base_url + "/")
            assert response.status == 200
            assert await response.data == b"Dummy server!"
            pool = await manager.connection_from_url(self.base_url)
            assert pool.timeout.connect_timeout == 5

    async def test_url_without_scheme_warns_and_requests(self) -> None:
        async with AsyncPoolManager(timeout=5, retries=False) as manager:
            with pytest.warns(DeprecationWarning, match="URLs without a scheme"):
                response = await manager.urlopen("GET", f"//{self.host}:{self.port}/")
            assert response.status == 200
            assert await response.data == b"Dummy server!"

    @pytest.mark.parametrize(
        "pool_manager_kwargs",
        ({}, {"retries": None}, {"retries": 1}, {"retries": Retry(1)}),
    )
    async def test_redirect(self, pool_manager_kwargs: dict[str, typing.Any]) -> None:
        async with AsyncPoolManager(**pool_manager_kwargs) as http:
            r = await http.request(
                "GET",
                f"{self.base_url}/redirect",
                fields={"target": f"{self.base_url}/"},
                redirect=False,
            )

            assert r.status == 303

            r = await http.request(
                "GET",
                f"{self.base_url}/redirect",
                fields={"target": f"{self.base_url}/"},
            )

            assert r.status == 200
            assert await r.data == b"Dummy server!"

    async def test_redirect_with_alt_top_level(self) -> None:
        from urllib3_future import AsyncPoolManager as APM  # type: ignore

        async with APM() as http:
            r = await http.request(
                "GET",
                f"{self.base_url}/redirect",
                fields={"target": f"{self.base_url}/"},
                redirect=False,
            )

            assert r.status == 303

            r = await http.request(
                "GET",
                f"{self.base_url}/redirect",
                fields={"target": f"{self.base_url}/"},
            )

            assert r.status == 200
            assert await r.data == b"Dummy server!"

    @pytest.mark.parametrize(
        "pool_manager_kwargs",
        ({}, {"retries": None}, {"retries": 2}, {"retries": Retry(2)}),
    )
    async def test_redirect_twice(
        self, pool_manager_kwargs: dict[str, typing.Any]
    ) -> None:
        async with AsyncPoolManager(**pool_manager_kwargs) as http:
            r = await http.request(
                "GET",
                f"{self.base_url}/redirect",
                fields={"target": f"{self.base_url}/redirect"},
                redirect=False,
            )

            assert r.status == 303

            r = await http.request(
                "GET",
                f"{self.base_url}/redirect",
                fields={"target": f"{self.base_url}/redirect?target={self.base_url}/"},
            )

            assert r.status == 200
            assert await r.data == b"Dummy server!"

    async def test_redirect_after(self, monkeypatch: pytest.MonkeyPatch) -> None:
        delays: list[float] = []

        async def sleep(seconds: float) -> None:
            delays.append(seconds)

        monkeypatch.setattr("urllib3.util.retry.asyncio", SimpleNamespace(sleep=sleep))
        async with AsyncPoolManager() as manager:
            response = await manager.request(
                "GET",
                f"{self.base_url}/redirect_after",
                retries=Retry(cache_response_body=True),
                preload_content=False,
            )
            assert response.status == 200
            assert delays == [1]
            await response.close()

    async def test_redirect_to_relative_url(self) -> None:
        async with AsyncPoolManager() as http:
            r = await http.request(
                "GET",
                f"{self.base_url}/redirect",
                fields={"target": "/redirect"},
                redirect=False,
            )

            assert r.status == 303

            r = await http.request(
                "GET", f"{self.base_url}/redirect", fields={"target": "/redirect"}
            )

            assert r.status == 200
            assert await r.data == b"Dummy server!"

    async def test_cross_host_redirect(self) -> None:
        async with AsyncPoolManager() as http:
            cross_host_location = f"{self.base_url_alt}/echo?a=b"
            with pytest.raises(MaxRetryError):
                await http.request(
                    "GET",
                    f"{self.base_url}/redirect",
                    fields={"target": cross_host_location},
                    timeout=LONG_TIMEOUT,
                    retries=0,
                )

            r = await http.request(
                "GET",
                f"{self.base_url}/redirect",
                fields={"target": f"{self.base_url_alt}/echo?a=b"},
                timeout=LONG_TIMEOUT,
                retries=1,
            )

            assert isinstance(r, AsyncHTTPResponse)
            assert r._pool is not None
            assert r._pool.host == self.host_alt

    async def test_too_many_redirects(self) -> None:
        async with AsyncPoolManager() as http:
            with pytest.raises(MaxRetryError):
                await http.request(
                    "GET",
                    f"{self.base_url}/redirect",
                    fields={
                        "target": f"{self.base_url}/redirect?target={self.base_url}/"
                    },
                    retries=1,
                    preload_content=False,
                )

            with pytest.raises(MaxRetryError):
                await http.request(
                    "GET",
                    f"{self.base_url}/redirect",
                    fields={
                        "target": f"{self.base_url}/redirect?target={self.base_url}/"
                    },
                    retries=Retry(total=None, redirect=1),
                    preload_content=False,
                )

            # Even with preload_content=False and raise on redirects, we reused the same
            # connection
            assert len(http.pools) == 1
            pool = await http.connection_from_host(self.host, self.port)
            assert pool.num_connections == 1

        # Check when retries are configured for the pool manager.
        async with AsyncPoolManager(retries=1) as http:
            with pytest.raises(MaxRetryError):
                await http.request(
                    "GET",
                    f"{self.base_url}/redirect",
                    fields={"target": f"/redirect?target={self.base_url}/"},
                )

            # Here we allow more retries for the request.
            response = await http.request(
                "GET",
                f"{self.base_url}/redirect",
                fields={"target": f"/redirect?target={self.base_url}/"},
                retries=2,
            )
            assert response.status == 200

    async def test_redirect_cross_host_remove_headers(self) -> None:
        async with AsyncPoolManager() as http:
            r = await http.request(
                "GET",
                f"{self.base_url}/redirect",
                fields={"target": f"{self.base_url_alt}/headers"},
                headers={
                    "Authorization": "foo",
                    "Proxy-Authorization": "bar",
                    "Cookie": "foo=bar",
                },
            )

            assert r.status == 200

            data = await r.json()

            assert "Authorization" not in data
            assert "Proxy-Authorization" not in data
            assert "Cookie" not in data

            r = await http.request(
                "GET",
                f"{self.base_url}/redirect",
                fields={"target": f"{self.base_url_alt}/headers"},
                headers={
                    "authorization": "foo",
                    "proxy-authorization": "baz",
                    "cookie": "foo=bar",
                },
            )

            assert r.status == 200

            data = await r.json()

            assert "authorization" not in data
            assert "Authorization" not in data
            assert "proxy-authorization" not in data
            assert "Proxy-Authorization" not in data
            assert "cookie" not in data
            assert "Cookie" not in data

    async def test_redirect_cross_host_headers_none(self) -> None:
        async with AsyncPoolManager(timeout=5, retries=1) as manager:
            response = await manager.urlopen(
                "GET",
                f"{self.base_url}/redirect?target={self.base_url_alt}/headers&status=302%20Found",
                headers=None,
            )
            assert response.status == 200
            assert response._pool is not None
            assert response._pool.host == self.host_alt

    async def test_redirect_cross_host_no_remove_headers(self) -> None:
        async with AsyncPoolManager() as http:
            r = await http.request(
                "GET",
                f"{self.base_url}/redirect",
                fields={"target": f"{self.base_url_alt}/headers"},
                headers={
                    "Authorization": "foo",
                    "Proxy-Authorization": "bar",
                    "Cookie": "foo=bar",
                },
                retries=Retry(remove_headers_on_redirect=[]),
            )

            assert r.status == 200

            data = await r.json()

            assert data["Authorization"] == "foo"
            assert data["Proxy-Authorization"] == "bar"
            assert data["Cookie"] == "foo=bar"

    async def test_redirect_cross_host_set_removed_headers(self) -> None:
        async with AsyncPoolManager() as http:
            r = await http.request(
                "GET",
                f"{self.base_url}/redirect",
                fields={"target": f"{self.base_url_alt}/headers"},
                headers={
                    "X-API-Secret": "foo",
                    "Authorization": "bar",
                    "Proxy-Authorization": "baz",
                    "Cookie": "foo=bar",
                },
                retries=Retry(remove_headers_on_redirect=["X-API-Secret"]),
            )

            assert r.status == 200

            data = await r.json()

            assert "X-API-Secret" not in data
            assert data["Authorization"] == "bar"
            assert data["Proxy-Authorization"] == "baz"
            assert data["Cookie"] == "foo=bar"

            headers = {
                "x-api-secret": "foo",
                "authorization": "bar",
                "proxy-authorization": "baz",
                "cookie": "foo=bar",
            }
            r = await http.request(
                "GET",
                f"{self.base_url}/redirect",
                fields={"target": f"{self.base_url_alt}/headers"},
                headers=headers,
                retries=Retry(remove_headers_on_redirect=["X-API-Secret"]),
            )

            assert r.status == 200

            data = await r.json()

            assert "x-api-secret" not in data
            assert "X-API-Secret" not in data
            assert data["Authorization"] == "bar"
            assert data["Proxy-Authorization"] == "baz"
            assert data["Cookie"] == "foo=bar"

            # Ensure the header argument itself is not modified in-place.
            assert headers == {
                "x-api-secret": "foo",
                "authorization": "bar",
                "proxy-authorization": "baz",
                "cookie": "foo=bar",
            }

    async def test_redirect_without_preload_releases_connection(self) -> None:
        async with AsyncPoolManager(block=True, maxsize=2) as http:
            r = await http.request(
                "GET", f"{self.base_url}/redirect", preload_content=False
            )
            assert isinstance(r, AsyncHTTPResponse)
            assert r._pool is not None
            assert r._pool.num_requests == 2
            assert r._pool.num_connections == 1
            assert len(http.pools) == 1
            await r.data  # consume content, avoid resource warning

    async def test_303_redirect_makes_request_lose_body(self) -> None:
        async with AsyncPoolManager() as http:
            response = await http.request(
                "POST",
                f"{self.base_url}/redirect",
                fields={
                    "target": f"{self.base_url}/headers_and_params",
                    "status": "303 See Other",
                },
            )
            data = await response.json()
            assert data["params"] == {}
            assert "Content-Type" not in HTTPHeaderDict(data["headers"])
            await response.data  # consume content, avoid resource warning

    @pytest.mark.parametrize("chunked_via", ["kwarg", "header"])
    async def test_303_redirect_makes_request_lose_body_framing(
        self, chunked_via: str
    ) -> None:
        # The body is dropped, so the redirected GET must not keep announcing
        # a chunked body that it is never going to send.
        request_headers: dict[str, str] = {}
        kw: dict[str, typing.Any] = {}
        if chunked_via == "kwarg":
            kw["chunked"] = True
        else:
            request_headers["Transfer-Encoding"] = "chunked"
        async with AsyncPoolManager() as http:
            response = await http.request(
                "POST",
                f"{self.base_url}/redirect?target={self.base_url}/headers_and_params",
                body=iter([b"xxxxxxxx"]),
                headers=request_headers,
                **kw,
            )
        headers = HTTPHeaderDict((await response.json())["headers"])
        assert "Transfer-Encoding" not in headers
        assert "Content-Length" not in headers

    async def test_unknown_scheme(self) -> None:
        async with AsyncPoolManager() as http:
            unknown_scheme = "unknown"
            unknown_scheme_url = f"{unknown_scheme}://host"
            with pytest.raises(URLSchemeUnknown) as e:
                r = await http.request("GET", unknown_scheme_url)
            assert e.value.scheme == unknown_scheme
            r = await http.request(
                "GET",
                f"{self.base_url}/redirect",
                fields={"target": unknown_scheme_url},
                redirect=False,
            )
            assert r.status == 303
            assert r.headers.get("Location") == unknown_scheme_url
            with pytest.raises(URLSchemeUnknown) as e:
                r = await http.request(
                    "GET",
                    f"{self.base_url}/redirect",
                    fields={"target": unknown_scheme_url},
                )
            assert e.value.scheme == unknown_scheme

    async def test_raise_on_redirect(self) -> None:
        async with AsyncPoolManager() as http:
            r = await http.request(
                "GET",
                f"{self.base_url}/redirect",
                fields={"target": f"{self.base_url}/redirect?target={self.base_url}/"},
                retries=Retry(total=None, redirect=1, raise_on_redirect=False),
            )

            assert r.status == 303

    async def test_raise_on_status(self) -> None:
        async with AsyncPoolManager() as http:
            with pytest.raises(MaxRetryError):
                # the default is to raise
                r = await http.request(
                    "GET",
                    f"{self.base_url}/status",
                    fields={"status": "500 Internal Server Error"},
                    retries=Retry(total=1, status_forcelist=range(500, 600)),
                )

            with pytest.raises(MaxRetryError):
                # raise explicitly
                r = await http.request(
                    "GET",
                    f"{self.base_url}/status",
                    fields={"status": "500 Internal Server Error"},
                    retries=Retry(
                        total=1, status_forcelist=range(500, 600), raise_on_status=True
                    ),
                )

            # don't raise
            r = await http.request(
                "GET",
                f"{self.base_url}/status",
                fields={"status": "500 Internal Server Error"},
                retries=Retry(
                    total=1, status_forcelist=range(500, 600), raise_on_status=False
                ),
            )

            assert r.status == 500

    async def test_missing_port(self) -> None:
        # Can a URL that lacks an explicit port like ':80' succeed, or
        # will all such URLs fail with an error?

        async with AsyncPoolManager() as http:
            # By globally adjusting `port_by_scheme` we pretend for a moment
            # that HTTP's default port is not 80, but is the port at which
            # our test server happens to be listening.
            port_by_scheme["http"] = self.port
            try:
                r = await http.request("GET", f"http://{self.host}/", retries=0)
            finally:
                port_by_scheme["http"] = 80

            assert r.status == 200
            assert await r.data == b"Dummy server!"

    async def test_headers(self) -> None:
        async with AsyncPoolManager(headers={"Foo": "bar"}) as http:
            r = await http.request("GET", f"{self.base_url}/headers")
            returned_headers = await r.json()
            assert returned_headers.get("Foo") == "bar"

            r = await http.request("POST", f"{self.base_url}/headers")
            returned_headers = await r.json()
            assert returned_headers.get("Foo") == "bar"

            r = await http.request_encode_url("GET", f"{self.base_url}/headers")
            returned_headers = await r.json()
            assert returned_headers.get("Foo") == "bar"

            r = await http.request_encode_body("POST", f"{self.base_url}/headers")
            returned_headers = await r.json()
            assert returned_headers.get("Foo") == "bar"

            r = await http.request_encode_url(
                "GET", f"{self.base_url}/headers", headers={"Baz": "quux"}
            )
            returned_headers = await r.json()
            assert returned_headers.get("Foo") is None
            assert returned_headers.get("Baz") == "quux"

            r = await http.request_encode_body(
                "GET", f"{self.base_url}/headers", headers={"Baz": "quux"}
            )
            returned_headers = await r.json()
            assert returned_headers.get("Foo") is None
            assert returned_headers.get("Baz") == "quux"

    async def test_headers_http_header_dict(self) -> None:
        # Test uses a list of headers to assert the order
        # that headers are sent in the request too.

        headers = HTTPHeaderDict()
        headers.add("Foo", "bar")
        headers.add("Multi", "1")
        headers.add("Baz", "quux")
        headers.add("Multi", "2")

        async with AsyncPoolManager(headers=headers) as http:
            r = await http.request("GET", f"{self.base_url}/multi_headers")
            returned_headers = (await r.json())["headers"]
            assert returned_headers[-4:] == [
                ["Foo", "bar"],
                ["Multi", "1"],
                ["Multi", "2"],
                ["Baz", "quux"],
            ]

            r = await http.request(
                "GET",
                f"{self.base_url}/multi_headers",
                headers={
                    **headers,
                    "Extra": "extra",
                    "Foo": "new",
                },
            )
            returned_headers = (await r.json())["headers"]
            assert returned_headers[-4:] == [
                ["Foo", "new"],
                ["Multi", "1, 2"],
                ["Baz", "quux"],
                ["Extra", "extra"],
            ]

    async def test_headers_http_multi_header_multipart(self) -> None:
        headers = HTTPHeaderDict()
        headers.add("Multi", "1")
        headers.add("Multi", "2")
        old_headers = headers.copy()

        async with AsyncPoolManager(headers=headers) as http:
            r = await http.request(
                "POST",
                f"{self.base_url}/multi_headers",
                fields={"k": "v"},
                multipart_boundary="b",
                encode_multipart=True,
            )
            returned_headers = (await r.json())["headers"]
            assert returned_headers[4:] == [
                ["Multi", "1"],
                ["Multi", "2"],
                ["Content-Type", "multipart/form-data; boundary=b"],
            ]
            # Assert that the previous headers weren't modified.
            assert headers == old_headers

            # Set a default value for the Content-Type
            headers["Content-Type"] = "multipart/form-data; boundary=b; field=value"
            r = await http.request(
                "POST",
                f"{self.base_url}/multi_headers",
                fields={"k": "v"},
                multipart_boundary="b",
                encode_multipart=True,
            )
            returned_headers = (await r.json())["headers"]
            assert returned_headers[4:] == [
                ["Multi", "1"],
                ["Multi", "2"],
                # Uses the set value, not the one that would be generated.
                ["Content-Type", "multipart/form-data; boundary=b; field=value"],
            ]

    async def test_body(self) -> None:
        async with AsyncPoolManager() as http:
            r = await http.request("POST", f"{self.base_url}/echo", body=b"test")
            assert await r.data == b"test"

    async def test_http_with_ssl_keywords(self) -> None:
        async with AsyncPoolManager(ca_certs="REQUIRED") as http:
            r = await http.request("GET", f"http://{self.host}:{self.port}/")
            assert r.status == 200

    async def test_http_with_server_hostname(self) -> None:
        async with AsyncPoolManager(server_hostname="example.com") as http:
            r = await http.request("GET", f"http://{self.host}:{self.port}/")
            assert r.status == 200

    async def test_http_with_ca_cert_dir(self) -> None:
        async with AsyncPoolManager(
            ca_certs="REQUIRED", ca_cert_dir="/nosuchdir"
        ) as http:
            r = await http.request("GET", f"http://{self.host}:{self.port}/")
            assert r.status == 200

    @pytest.mark.parametrize(
        ["target", "expected_target"],
        [
            ("/echo_uri?q=1#fragment", b"/echo_uri?q=1"),
            ("/echo_uri?#", b"/echo_uri?"),
            ("/echo_uri#?", b"/echo_uri"),
            ("/echo_uri#?#", b"/echo_uri"),
            ("/echo_uri??#", b"/echo_uri??"),
            ("/echo_uri?%3f#", b"/echo_uri?%3F"),
            ("/echo_uri?%3F#", b"/echo_uri?%3F"),
            ("/echo_uri?[]", b"/echo_uri?%5B%5D"),
        ],
    )
    async def test_encode_http_target(
        self, target: str, expected_target: bytes
    ) -> None:
        async with AsyncPoolManager() as http:
            url = f"http://{self.host}:{self.port}{target}"
            r = await http.request("GET", url)
            assert await r.data == expected_target

    @pytest.mark.parametrize(
        "retries",
        (0, Retry(total=0), Retry(redirect=0), Retry(total=0, redirect=0)),
    )
    async def test_redirects_disabled_for_pool_manager_with_0(
        self, retries: int | Retry
    ) -> None:
        """
        Check handling redirects when retries is set to 0 on the pool
        manager.
        """
        async with AsyncPoolManager(retries=retries) as http:
            with pytest.raises(MaxRetryError):
                await http.request("GET", f"{self.base_url}/redirect")

            # Setting redirect=True should not change the behavior.
            with pytest.raises(MaxRetryError):
                await http.request("GET", f"{self.base_url}/redirect", redirect=True)

            # Setting redirect=False should not make it follow the redirect,
            # but MaxRetryError should not be raised.
            response = await http.request(
                "GET", f"{self.base_url}/redirect", redirect=False
            )
            assert response.status == 303

    @pytest.mark.parametrize(
        "retries",
        (
            False,
            Retry(total=False),
            Retry(redirect=False),
            Retry(total=False, redirect=False),
        ),
    )
    async def test_redirects_disabled_for_pool_manager_with_false(
        self, retries: bool | Retry
    ) -> None:
        """
        Check that setting retries set to False on the pool manager disables
        raising MaxRetryError and redirect=True does not change the
        behavior.
        """
        async with AsyncPoolManager(retries=retries) as http:
            response = await http.request("GET", f"{self.base_url}/redirect")
            assert response.status == 303

            response = await http.request(
                "GET", f"{self.base_url}/redirect", redirect=True
            )
            assert response.status == 303

            response = await http.request(
                "GET", f"{self.base_url}/redirect", redirect=False
            )
            assert response.status == 303

    async def test_redirects_disabled_for_individual_request(self) -> None:
        """
        Check handling redirects when they are meant to be disabled
        on the request level.
        """
        async with AsyncPoolManager() as http:
            # Check when redirect is not passed.
            with pytest.raises(MaxRetryError):
                await http.request("GET", f"{self.base_url}/redirect", retries=0)
            response = await http.request(
                "GET", f"{self.base_url}/redirect", retries=False
            )
            assert response.status == 303

            # Check when redirect=True.
            with pytest.raises(MaxRetryError):
                await http.request(
                    "GET", f"{self.base_url}/redirect", retries=0, redirect=True
                )
            response = await http.request(
                "GET", f"{self.base_url}/redirect", retries=False, redirect=True
            )
            assert response.status == 303

            # Check when redirect=False.
            response = await http.request(
                "GET", f"{self.base_url}/redirect", retries=0, redirect=False
            )
            assert response.status == 303
            response = await http.request(
                "GET", f"{self.base_url}/redirect", retries=False, redirect=False
            )
            assert response.status == 303

    async def test_top_level_request(self) -> None:
        async with AsyncPoolManager() as pm:
            r = await pm.request("GET", f"{self.base_url}/")
            assert r.status == 200
            assert await r.data == b"Dummy server!"

    async def test_top_level_request_with_body(self) -> None:
        async with AsyncPoolManager() as pm:
            r = await pm.request("POST", f"{self.base_url}/echo", body=b"test")
            assert r.status == 200
            assert await r.data == b"test"

    async def test_top_level_request_with_preload_content(self) -> None:
        async with AsyncPoolManager() as pm:
            r = await pm.request("GET", f"{self.base_url}/echo", preload_content=False)
            assert r.status == 200
            assert r.connection is not None
            await r.data
            assert r.connection is None

    async def test_top_level_request_with_decode_content(self) -> None:
        async with AsyncPoolManager() as pm:
            r = await pm.request(
                "GET",
                f"{self.base_url}/encodingrequest",
                headers={"accept-encoding": "gzip"},
                decode_content=False,
            )
            assert r.status == 200
            assert gzip.decompress(await r.data) == b"hello, world!"

            r = await pm.request(
                "GET",
                f"{self.base_url}/encodingrequest",
                headers={"accept-encoding": "gzip"},
                decode_content=True,
            )
            assert r.status == 200
            assert await r.data == b"hello, world!"

    async def test_top_level_request_with_redirect(self) -> None:
        async with AsyncPoolManager() as pm:
            r = await pm.request(
                "GET",
                f"{self.base_url}/redirect",
                fields={"target": f"{self.base_url}/"},
                redirect=False,
            )

            assert r.status == 303

            r = await pm.request(
                "GET",
                f"{self.base_url}/redirect",
                fields={"target": f"{self.base_url}/"},
                redirect=True,
            )

            assert r.status == 200
            assert await r.data == b"Dummy server!"

    async def test_top_level_request_with_retries(self) -> None:
        async with AsyncPoolManager() as pm:
            r = await pm.request("GET", f"{self.base_url}/redirect", retries=False)
            assert r.status == 303

            r = await pm.request("GET", f"{self.base_url}/redirect", retries=3)
            assert r.status == 200

    async def test_top_level_request_with_timeout(self) -> None:
        async with AsyncPoolManager() as pm:
            r = await pm.request(
                "GET", f"{self.base_url}/redirect", timeout=2.5, retries=3
            )
            assert r.status == 200

    @pytest.mark.parametrize(
        "headers",
        [
            None,
            {"content-Type": "application/json"},
            {"content-Type": "text/plain"},
            {"attribute": "value", "CONTENT-TYPE": "application/json"},
            HTTPHeaderDict(cookie="foo, bar"),
        ],
    )
    async def test_request_with_json(self, headers: HTTPHeaderDict) -> None:
        body = {"attribute": "value"}
        async with AsyncPoolManager() as pm:
            r = await pm.request(
                method="POST",
                url=f"{self.base_url}/echo_json",
                headers=headers,
                json=body,
            )
            assert r.status == 200
            assert await r.json() == body
            if headers is not None and "application/json" not in headers.values():
                assert "text/plain" in r.headers["Content-Type"].replace(" ", "").split(
                    ","
                )
            else:
                assert "application/json" in r.headers["Content-Type"].replace(
                    " ", ""
                ).split(",")

    async def test_top_level_request_with_json_with_httpheaderdict(self) -> None:
        body = {"attribute": "value"}
        header = HTTPHeaderDict(cookie="foo, bar")
        async with AsyncPoolManager(headers=header) as pm:
            r = await pm.request(
                method="POST", url=f"{self.base_url}/echo_json", json=body
            )
            assert r.status == 200
            assert await r.json() == body
            assert "application/json" in r.headers["Content-Type"].replace(
                " ", ""
            ).split(",")

    async def test_top_level_request_with_body_and_json(self) -> None:
        match = "request got values for both 'body' and 'json' parameters which are mutually exclusive"
        async with AsyncPoolManager() as pm:
            with pytest.raises(TypeError, match=match):
                body = {"attribute": "value"}
                await pm.request(
                    method="POST", url=f"{self.base_url}/echo", body="", json=body
                )

    async def test_top_level_request_with_invalid_body(self) -> None:
        class BadBody:
            def __repr__(self) -> str:
                return "<BadBody>"

        async with AsyncPoolManager() as pm:
            with pytest.raises(TypeError) as e:
                await pm.request(  # type: ignore[call-overload]
                    method="POST",
                    url=f"{self.base_url}/echo",
                    body=BadBody(),
                )
            assert str(e.value) == (
                "'body' must be a bytes-like object, file-like "
                "object, or iterable. Instead was <BadBody>"
            )


@pytest.mark.asyncio
class TestAsyncPoolManagerSSERetry(HTTPDummyServerTestCase):
    @classmethod
    def setup_class(cls) -> None:
        super().setup_class()
        cls.base_url = f"http://{cls.host}:{cls.port}"

    async def test_sse_retry_on_status_forcelist(self) -> None:
        """Async counterpart of TestPoolManagerSSERetry.

        A request to an sse:// (psse:// over HTTP) URL must respect retries
        configured with status_forcelist. The flaky_sse endpoint returns 500
        on the first call and a valid event-stream on the second.
        """
        from urllib3.contrib.webextensions._async import (
            AsyncServerSideEventExtensionFromHTTP,
        )

        retry = Retry(total=2, status_forcelist=[500])

        sse_url = self.base_url.replace("http://", "psse://") + "/flaky_sse"

        async with AsyncPoolManager(retries=retry) as http:
            resp = await http.urlopen(
                "GET",
                sse_url,
                headers={"test-name": "async_test_sse_retry_on_status_forcelist"},
            )

            # the second attempt should have succeeded
            assert resp.status == 200

            # the SSE extension must be auto-attached
            assert resp.extension is not None
            assert isinstance(resp.extension, AsyncServerSideEventExtensionFromHTTP)

            events = []
            while resp.extension.closed is False:
                ev = await resp.extension.next_payload()
                if ev is not None:
                    events.append(ev)

            assert len(events) == 2
            assert resp.extension.closed is True

            for event in events:
                payload = event.json()  # type: ignore[attr-defined]
                assert "timestamp" in payload
                assert "msg" in payload


@pytest.mark.skipif(not HAS_IPV6, reason="IPv6 is not supported on this system")
@pytest.mark.asyncio
class TestIPv6AsyncPoolManager(IPv6HTTPDummyServerTestCase):
    @classmethod
    def setup_class(cls) -> None:
        super().setup_class()
        cls.base_url = f"http://[{cls.host}]:{cls.port}"

    async def test_ipv6(self) -> None:
        async with AsyncPoolManager() as http:
            await http.request("GET", self.base_url)
