from __future__ import annotations

import asyncio
import errno
import io
import socket
import ssl
import sys
import time
import typing
import warnings
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, Thread
from typing import Any
from unittest import mock
from urllib.parse import urlencode

import pytest

from dummyserver.server import DEFAULT_CA, HAS_IPV6_AND_DNS, NoIPv6Warning
from dummyserver.testcase import (
    HTTPDummyServerTestCase,
    HTTPSDummyServerTestCase,
    SocketDummyServerTestCase,
)
from test import LONG_TIMEOUT, SHORT_TIMEOUT, TIMEOUT_TOLERANCE
from test.traffic_police_helpers import (
    ObservedPool,
    ObservedTrafficPolice,
)
from test.with_dummyserver.conftest import HTTP2Peer
from urllib3 import (
    HTTPSConnectionPool,
    HttpVersion,
    PoolManager,
    ResolverDescription,
    ResponsePromise,
    encode_multipart_formdata,
)
from urllib3._async.response import AsyncHTTPResponse
from urllib3._collections import HTTPHeaderDict
from urllib3._typing import _TYPE_FIELD_VALUE_TUPLE, _TYPE_TIMEOUT
from urllib3.connection import HTTPConnection, _get_default_user_agent
from urllib3.connectionpool import HTTPConnectionPool, idle_conn_watch_task
from urllib3.contrib.resolver.in_memory import InMemoryResolver
from urllib3.exceptions import (
    ClosedPoolError,
    ConnectTimeoutError,
    DecodeError,
    EmptyPoolError,
    MaxRetryError,
    NameResolutionError,
    NewConnectionError,
    ProtocolError,
    ReadTimeoutError,
    SSLError,
    UnrewindableBodyError,
)
from urllib3.response import HTTPResponse
from urllib3.util import SKIP_HEADER, SKIPPABLE_HEADERS
from urllib3.util.retry import RequestHistory, Retry
from urllib3.util.timeout import Timeout
from urllib3.util.traffic_police import (
    UnavailableTraffic,
)

from .. import INVALID_SOURCE_ADDRESSES, TARPIT_HOST, VALID_SOURCE_ADDRESSES
from ..conftest import DNSHTTPSServer
from ..port_helpers import find_unused_port


def wait_for_socket(ready_event: Event) -> None:
    ready_event.wait()
    ready_event.clear()


class TestConnectionPoolTimeouts(SocketDummyServerTestCase):
    def test_timeout_float(self) -> None:
        block_event = Event()
        ready_event = self.start_basic_handler(block_send=block_event, num=2)

        with HTTPConnectionPool(self.host, self.port, retries=False) as pool:
            wait_for_socket(ready_event)
            with pytest.raises(ReadTimeoutError):
                pool.request("GET", "/", timeout=SHORT_TIMEOUT)
            block_event.set()  # Release block

            # Shouldn't raise this time
            wait_for_socket(ready_event)
            block_event.set()  # Pre-release block
            pool.request("GET", "/", timeout=LONG_TIMEOUT)

    def test_conn_closed(self) -> None:
        block_event = Event()
        self.start_basic_handler(block_send=block_event, num=1)

        with HTTPConnectionPool(
            self.host, self.port, timeout=SHORT_TIMEOUT, retries=False
        ) as pool:
            conn = pool._get_conn()
            pool._put_conn(conn)
            try:
                with pytest.raises(ReadTimeoutError):
                    pool.urlopen("GET", "/")
                if not conn.is_closed:
                    with pytest.raises(socket.error):
                        conn.sock.recv(1024)  # type: ignore[union-attr]
            finally:
                pool._put_conn(conn)

            block_event.set()

    def test_timeout(self) -> None:
        # Requests should time out when expected
        block_event = Event()
        ready_event = self.start_basic_handler(block_send=block_event, num=3)

        # Pool-global timeout
        short_timeout = Timeout(read=SHORT_TIMEOUT)
        with HTTPConnectionPool(
            self.host, self.port, timeout=short_timeout, retries=False
        ) as pool:
            wait_for_socket(ready_event)
            block_event.clear()
            with pytest.raises(ReadTimeoutError):
                pool.request("GET", "/")
            block_event.set()  # Release request

        # Request-specific timeouts should raise errors
        with HTTPConnectionPool(
            self.host, self.port, timeout=short_timeout, retries=False
        ) as pool:
            wait_for_socket(ready_event)
            now = time.perf_counter()
            with pytest.raises(ReadTimeoutError):
                pool.request("GET", "/", timeout=LONG_TIMEOUT)
            delta = time.perf_counter() - now

            message = "timeout was pool-level SHORT_TIMEOUT rather than request-level LONG_TIMEOUT"
            assert delta >= LONG_TIMEOUT - TIMEOUT_TOLERANCE, message
            block_event.set()  # Release request

            # Timeout passed directly to request should raise a request timeout
            wait_for_socket(ready_event)
            with pytest.raises(ReadTimeoutError):
                pool.request("GET", "/", timeout=SHORT_TIMEOUT)
            block_event.set()  # Release request

    def test_connect_timeout(self) -> None:
        url = "/"
        host, port = TARPIT_HOST, 80
        timeout = Timeout(connect=SHORT_TIMEOUT)

        # Pool-global timeout
        with HTTPConnectionPool(host, port, timeout=timeout) as pool:
            conn = pool._get_conn()
            with pytest.raises(ConnectTimeoutError):
                pool._make_request(conn, "GET", url)

            # Retries
            retries = Retry(connect=0)
            with pytest.raises(MaxRetryError):
                pool.request("GET", url, retries=retries)

        # Request-specific connection timeouts
        big_timeout = Timeout(read=LONG_TIMEOUT, connect=LONG_TIMEOUT)
        with HTTPConnectionPool(host, port, timeout=big_timeout, retries=False) as pool:
            conn = pool._get_conn()
            with pytest.raises(ConnectTimeoutError):
                pool._make_request(conn, "GET", url, timeout=timeout)

            pool._put_conn(conn)
            with pytest.raises(ConnectTimeoutError):
                pool.request("GET", url, timeout=timeout)

    def test_total_applies_connect(self) -> None:
        host, port = TARPIT_HOST, 80

        timeout = Timeout(total=None, connect=SHORT_TIMEOUT)
        with HTTPConnectionPool(host, port, timeout=timeout) as pool:
            conn = pool._get_conn()
            try:
                with pytest.raises(ConnectTimeoutError):
                    pool._make_request(conn, "GET", "/")
            finally:
                conn.close()

        timeout = Timeout(connect=3, read=5, total=SHORT_TIMEOUT)
        with HTTPConnectionPool(host, port, timeout=timeout) as pool:
            conn = pool._get_conn()
            try:
                with pytest.raises(ConnectTimeoutError):
                    pool._make_request(conn, "GET", "/")
            finally:
                conn.close()

    def test_total_timeout(self) -> None:
        block_event = Event()
        ready_event = self.start_basic_handler(block_send=block_event, num=2)

        wait_for_socket(ready_event)
        # This will get the socket to raise an EAGAIN on the read
        timeout = Timeout(connect=3, read=SHORT_TIMEOUT)
        with HTTPConnectionPool(
            self.host, self.port, timeout=timeout, retries=False
        ) as pool:
            with pytest.raises(ReadTimeoutError):
                pool.request("GET", "/")

            block_event.set()
            wait_for_socket(ready_event)
            block_event.clear()

        # The connect should succeed and this should hit the read timeout
        timeout = Timeout(connect=3, read=5, total=SHORT_TIMEOUT)
        with HTTPConnectionPool(
            self.host, self.port, timeout=timeout, retries=False
        ) as pool:
            with pytest.raises(ReadTimeoutError):
                pool.request("GET", "/")

    def test_create_connection_timeout(self) -> None:
        self.start_basic_handler(block_send=Event(), num=0)  # needed for self.port

        timeout = Timeout(connect=SHORT_TIMEOUT, total=LONG_TIMEOUT)
        with HTTPConnectionPool(
            TARPIT_HOST, self.port, timeout=timeout, retries=False
        ) as pool:
            conn = pool._new_conn()
            with pytest.raises(ConnectTimeoutError):
                conn.connect()


class TestConnectionPool(HTTPDummyServerTestCase):
    @pytest.mark.parametrize(
        "path,status",
        [("/", 200), ("/not_found", 404), ("/redirect?compressed=true", 303)],
    )
    @pytest.mark.parametrize("release_conn", [False, True])
    def test_discarded_unread_responses_do_not_exhaust_pool(
        self, release_conn: bool, path: str, status: int
    ) -> None:
        import gc

        with HTTPConnectionPool(
            self.host,
            self.port,
            maxsize=1,
            block=True,
            timeout=5,
            retries=Retry(
                total=0,
                status_forcelist=[404],
                raise_on_status=False,
                raise_on_redirect=False,
            ),
            background_watch_delay=None,
        ) as pool:
            for _ in range(3):
                response = pool.request(
                    "GET",
                    path,
                    preload_content=False,
                    pool_timeout=5,
                    release_conn=release_conn,
                )
                assert response.status == status
                del response
                gc.collect()
            # Also wait for cleanup of the final abandoned response.
            assert (pool.request("GET", "/", pool_timeout=5)).status == 200

    def test_resolver_connection_without_ipv6(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from urllib3.util import connection

        # Only override the capability probe; resolution and HTTP use real sockets.
        monkeypatch.setattr(connection, "HAS_IPV6", False)
        with HTTPConnectionPool(
            self.host,
            self.port,
            socket_family=socket.AF_INET6,
            timeout=5,
            retries=False,
        ) as pool:
            response = pool.request("GET", "/", preload_content=False)
            try:
                assert response.status == 200
                assert response.connection is not None
                assert response.connection.sock is not None
                assert response.connection.sock.family == socket.AF_INET
                response.drain_conn()
            finally:
                response.close()

    @pytest.mark.parametrize("as_list", [False, True])
    def test_pool_resolver_configuration(self, as_list: bool) -> None:
        resolver = ["system://default"] if as_list else "system://default"
        with HTTPConnectionPool(
            "localhost", self.port, resolver=resolver, timeout=5
        ) as pool:
            response = pool.request("GET", "/")
            assert response.status == 200

    @pytest.mark.parametrize("ca_option", ["ca_certs", "ca_cert_data", "ca_cert_dir"])
    @pytest.mark.parametrize("override", [False, True])
    def test_pool_resolver_ca_configuration(
        self,
        dns_https_server: DNSHTTPSServer,
        ca_option: str,
        override: bool,
        tmp_path: Path,
    ) -> None:
        server = dns_https_server.config
        assert server.ca_certs is not None
        pem = Path(server.ca_certs).read_text()
        trusted = {
            "ca_certs": server.ca_certs,
            "ca_cert_data": pem,
            "ca_cert_dir": str(tmp_path),
        }[ca_option]
        rd = ResolverDescription.from_url(
            f"doh://{server.host}:{server.port}/resolve?timeout=5"
        )
        # The directory case also trusts the fixture CA in memory; the directory
        # still needs to be forwarded without overwriting resolver-specific options.
        if ca_option == "ca_cert_dir":
            rd["ca_cert_data"] = pem
        if override:
            rd[ca_option] = trusted
        options: dict[str, typing.Any] = {
            ca_option: str(tmp_path / "unused") if override else trusted
        }
        with HTTPConnectionPool(self.host, self.port, resolver=[rd], **options) as pool:
            addresses = pool._resolver.getaddrinfo(
                "pool-config.test", 443, socket.AF_INET, socket.SOCK_STREAM
            )
            assert addresses[0][-1] == ("192.0.2.1", 443)
            assert rd.kwargs[ca_option] == trusted
        assert dns_https_server.requests

    @pytest.mark.parametrize("host", ["example.com", b"example.com", 123])
    def test_header_value_types(self, host: str | bytes | int) -> None:
        with HTTPConnectionPool(self.host, self.port, timeout=LONG_TIMEOUT) as pool:
            response = pool.request(
                "GET",
                "/headers",
                headers={
                    "Host": host,  # type: ignore[dict-item]
                    "X-Text": "text",
                    "X-Bytes": b"bytes",  # type: ignore[dict-item]
                    "X-Number": 42,  # type: ignore[dict-item]
                },
            )
            assert response.status == 200
            headers = response.json()
            assert headers["Host"] == ("123" if host == 123 else "example.com")
            assert headers["X-Text"] == "text"
            assert headers["X-Bytes"] == "bytes"
            assert headers["X-Number"] == "42"

    def test_skip_host_header(self) -> None:
        with HTTPConnectionPool(
            self.host, self.port, timeout=LONG_TIMEOUT, retries=False
        ) as pool:
            with pytest.raises(ProtocolError, match="without the `Host` header"):
                pool.request("GET", "/headers", headers={"Host": SKIP_HEADER})

    def test_request_with_custom_connect(self) -> None:
        class CustomConnection(HTTPConnection):
            def connect(self) -> None:
                # A downstream connect() override may only open the socket.
                self.sock = self._new_conn()

        conn = CustomConnection(self.host, self.port, timeout=LONG_TIMEOUT)
        try:
            conn.request("POST", "/echo", body=b"custom connection")
            response = conn.getresponse()
            assert response.status == 200
            assert response.version == 11
            assert response.data == b"custom connection"
        finally:
            conn.close()

    @pytest.mark.parametrize("content_length", ["", "invalid"])
    def test_invalid_content_length(self, content_length: str) -> None:
        with HTTPConnectionPool(
            self.host, self.port, timeout=LONG_TIMEOUT, retries=False
        ) as pool:
            with pytest.raises(ProtocolError, match="Invalid content-length"):
                pool.request(
                    "POST",
                    "/echo",
                    body=b"data",
                    headers={"Content-Length": content_length},
                )

    def test_get(self) -> None:
        with HTTPConnectionPool(self.host, self.port) as pool:
            r = pool.request("GET", "/specific_method", fields={"method": "GET"})
            assert r.status == 200, r.data

    def test_post_url(self) -> None:
        with HTTPConnectionPool(self.host, self.port) as pool:
            r = pool.request("POST", "/specific_method", fields={"method": "POST"})
            assert r.status == 200, r.data

    def test_urlopen_put(self) -> None:
        with HTTPConnectionPool(self.host, self.port) as pool:
            r = pool.urlopen("PUT", "/specific_method?method=PUT")
            assert r.status == 200, r.data

    def test_wrong_specific_method(self) -> None:
        # To make sure the dummy server is actually returning failed responses
        with HTTPConnectionPool(self.host, self.port) as pool:
            r = pool.request("GET", "/specific_method", fields={"method": "POST"})
            assert r.status == 400, r.data

        with HTTPConnectionPool(self.host, self.port) as pool:
            r = pool.request("POST", "/specific_method", fields={"method": "GET"})
            assert r.status == 400, r.data

    def test_upload(self) -> None:
        data = "I'm in ur multipart form-data, hazing a cheezburgr"
        fields: dict[str, _TYPE_FIELD_VALUE_TUPLE] = {
            "upload_param": "filefield",
            "upload_filename": "lolcat.txt",
            "filefield": ("lolcat.txt", data),
        }
        fields["upload_size"] = len(data)  # type: ignore

        with HTTPConnectionPool(self.host, self.port) as pool:
            r = pool.request("POST", "/upload", fields=fields)
            assert r.status == 200, r.data

    def test_one_name_multiple_values(self) -> None:
        fields = [("foo", "a"), ("foo", "b")]

        with HTTPConnectionPool(self.host, self.port) as pool:
            # urlencode
            r = pool.request("GET", "/echo", fields=fields)
            assert r.data == b"foo=a&foo=b"

            # multipart
            r = pool.request("POST", "/echo", fields=fields)
            assert r.data.count(b'name="foo"') == 2

    def test_text_body_without_content_type(self) -> None:
        text = '{"name":"café"}'
        with io.TextIOWrapper(io.BytesIO(text.encode()), encoding="utf-8") as file:
            with HTTPConnectionPool(self.host, self.port) as pool:
                for body in (text, io.StringIO(text), file):
                    response = pool.request("POST", "/headers", body=body)
                    assert "Content-Type" not in response.json()

    def test_request_method_body(self) -> None:
        with HTTPConnectionPool(self.host, self.port) as pool:
            body = b"hi"
            r = pool.request("POST", "/echo", body=body)
            assert r.data == body

            fields = [("hi", "hello")]
            with pytest.raises(TypeError):
                pool.request("POST", "/echo", body=body, fields=fields)

    def test_unicode_upload(self) -> None:
        fieldname = "myfile"
        filename = "\xe2\x99\xa5.txt"
        data = "\xe2\x99\xa5".encode()
        size = len(data)

        fields: dict[str, _TYPE_FIELD_VALUE_TUPLE] = {
            "upload_param": fieldname,
            "upload_filename": filename,
            fieldname: (filename, data),
        }
        fields["upload_size"] = size  # type: ignore
        with HTTPConnectionPool(self.host, self.port) as pool:
            r = pool.request("POST", "/upload", fields=fields)
            assert r.status == 200, r.data

    def test_nagle(self) -> None:
        """Test that connections have TCP_NODELAY turned on"""
        # This test needs to be here in order to be run. socket.create_connection actually tries
        # to connect to the host provided so we need a dummyserver to be running.
        with HTTPConnectionPool(self.host, self.port) as pool:
            conn = pool._get_conn()
            try:
                pool._make_request(conn, "GET", "/")
                tcp_nodelay_setting = conn.sock.getsockopt(  # type: ignore[union-attr]
                    socket.IPPROTO_TCP, socket.TCP_NODELAY
                )
                assert tcp_nodelay_setting
            finally:
                conn.close()

    @pytest.mark.parametrize(
        "socket_options",
        [
            [(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)],
            ((socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1),),
        ],
    )
    def test_socket_options(self, socket_options: tuple[int, int, int]) -> None:
        """Test that connections accept socket options."""
        # This test needs to be here in order to be run. socket.create_connection actually tries to
        # connect to the host provided so we need a dummyserver to be running.
        with HTTPConnectionPool(
            self.host,
            self.port,
            socket_options=socket_options,
        ) as pool:
            # Get the socket of a new connection.
            s = pool._new_conn()._new_conn()
            try:
                using_keepalive = (
                    s.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) > 0
                )
                assert using_keepalive
            finally:
                s.close()

    @pytest.mark.parametrize("socket_options", [None, []])
    def test_disable_default_socket_options(
        self, socket_options: list[int] | None
    ) -> None:
        """Test that passing None or empty list disables all socket options."""
        # This test needs to be here in order to be run. socket.create_connection actually tries
        # to connect to the host provided so we need a dummyserver to be running.
        with HTTPConnectionPool(
            self.host, self.port, socket_options=socket_options
        ) as pool:
            s = pool._new_conn()._new_conn()
            try:
                using_nagle = s.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY) == 0
                assert using_nagle
            finally:
                s.close()

    def test_defaults_are_applied(self) -> None:
        """Test that modifying the default socket options works."""
        # This test needs to be here in order to be run. socket.create_connection actually tries
        # to connect to the host provided so we need a dummyserver to be running.
        with HTTPConnectionPool(self.host, self.port) as pool:
            # Get the HTTPConnection instance
            conn = pool._new_conn()
            try:
                # Update the default socket options
                assert conn.socket_options is not None
                conn.socket_options += [(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)]  # type: ignore[operator]
                s = conn._new_conn()
                nagle_disabled = (
                    s.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY) > 0
                )
                using_keepalive = (
                    s.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) > 0
                )
                assert nagle_disabled
                assert using_keepalive
            finally:
                conn.close()
                s.close()

    @pytest.mark.skipif(
        not sys.platform.startswith("linux"),
        reason="TCP_KEEPIDLE introspection is Linux-specific",
    )
    def test_user_keepalive_settings_are_preserved(self) -> None:
        """Regression: ``enable_keepalive`` must not override SO_KEEPALIVE
        timers when the end user already enabled keepalive via
        ``socket_options`` (e.g. with custom TCP_KEEPIDLE)."""
        assert hasattr(socket, "TCP_KEEPIDLE")
        sentinel_idle = 4242  # distinct from DEFAULT_KEEPALIVE_IDLE_WINDOW (60)
        # Sanity check: the value really differs from our default so that the
        # assertion below would catch an accidental override.
        from urllib3._constant import DEFAULT_KEEPALIVE_IDLE_WINDOW

        assert sentinel_idle != int(DEFAULT_KEEPALIVE_IDLE_WINDOW)

        user_socket_options = [
            (socket.IPPROTO_TCP, socket.TCP_NODELAY, 1),
            (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1),
            (socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, sentinel_idle),
        ]

        with HTTPConnectionPool(
            self.host, self.port, socket_options=user_socket_options
        ) as pool:
            conn = pool._get_conn()
            try:
                # Issue a real request so that the backend's
                # ``enable_keepalive`` path actually runs.
                pool._make_request(conn, "GET", "/")
                assert conn.sock is not None
                using_keepalive = (
                    conn.sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) > 0
                )
                tcp_keepidle = conn.sock.getsockopt(
                    socket.IPPROTO_TCP, socket.TCP_KEEPIDLE
                )
                assert using_keepalive
                assert tcp_keepidle == sentinel_idle, (
                    f"enable_keepalive overrode user TCP_KEEPIDLE "
                    f"(expected {sentinel_idle}, got {tcp_keepidle})"
                )
            finally:
                conn.close()

    def test_connection_error_retries(self) -> None:
        """ECONNREFUSED error should raise a connection error, with retries"""
        port = find_unused_port()
        with HTTPConnectionPool(self.host, port) as pool:
            with pytest.raises(MaxRetryError) as e:
                pool.request("GET", "/", retries=Retry(connect=3))
            assert type(e.value.reason) == NewConnectionError

    def test_timeout_success(self) -> None:
        timeout = Timeout(connect=3, read=5, total=None)
        with HTTPConnectionPool(self.host, self.port, timeout=timeout) as pool:
            pool.request("GET", "/")
            # This should not raise a "Timeout already started" error
            pool.request("GET", "/")

        with HTTPConnectionPool(self.host, self.port, timeout=timeout) as pool:
            # This should also not raise a "Timeout already started" error
            pool.request("GET", "/")

        timeout = Timeout(total=None)
        with HTTPConnectionPool(self.host, self.port, timeout=timeout) as pool:
            pool.request("GET", "/")

    socket_timeout_reuse_testdata = pytest.mark.parametrize(
        ["timeout", "expect_settimeout_calls"],
        [
            (1, (1, 1)),
            (None, (None, None)),
            (Timeout(read=4), (None, 4)),
            (Timeout(read=4, connect=5), (5, 4)),
            (Timeout(connect=6), (6, None)),
        ],
    )

    @socket_timeout_reuse_testdata
    def test_socket_timeout_updated_on_reuse_constructor(
        self,
        timeout: _TYPE_TIMEOUT,
        expect_settimeout_calls: typing.Sequence[float | None],
    ) -> None:
        with HTTPConnectionPool(self.host, self.port, timeout=timeout) as pool:
            # Make a request to create a new connection.
            pool.urlopen("GET", "/")

            # Grab the connection and mock the inner socket.
            assert pool.pool is not None
            conn = pool.pool.get_nowait()
            conn_sock = mock.Mock(wraps=conn.sock)  # type: ignore[union-attr]
            conn.sock = conn_sock  # type: ignore[union-attr]
            pool._put_conn(conn)  # type: ignore[arg-type]

            # Assert that sock.settimeout() is called with the new connect timeout, then the read timeout.
            pool.urlopen("GET", "/", timeout=timeout)
            conn_sock.settimeout.assert_has_calls(
                [mock.call(x) for x in expect_settimeout_calls]
            )

    @socket_timeout_reuse_testdata
    def test_socket_timeout_updated_on_reuse_parameter(
        self,
        timeout: _TYPE_TIMEOUT,
        expect_settimeout_calls: typing.Sequence[float | None],
    ) -> None:
        with HTTPConnectionPool(self.host, self.port) as pool:
            # Make a request to create a new connection.
            pool.urlopen("GET", "/", timeout=LONG_TIMEOUT)

            # Grab the connection and mock the inner socket.
            assert pool.pool is not None
            conn = pool.pool.get_nowait()
            conn_sock = mock.Mock(wraps=conn.sock)  # type: ignore[union-attr]
            conn.sock = conn_sock  # type: ignore[union-attr]
            pool._put_conn(conn)  # type: ignore[arg-type]

            # Assert that sock.settimeout() is called with the new connect timeout, then the read timeout.
            pool.urlopen("GET", "/", timeout=timeout)
            conn_sock.settimeout.assert_has_calls(
                [mock.call(x) for x in expect_settimeout_calls]
            )

    def test_tunnel(self) -> None:
        # note the actual httplib.py has no tests for this functionality
        timeout = Timeout(total=None)
        with HTTPConnectionPool(self.host, self.port, timeout=timeout) as pool:
            conn = pool._get_conn()
            try:
                conn.set_tunnel(self.host, self.port)
                with mock.patch.object(
                    conn, "_tunnel", create=True, return_value=None
                ) as conn_tunnel:
                    pool._make_request(conn, "GET", "/")
                conn_tunnel.assert_called_once_with()
            finally:
                conn.close()

        # test that it's not called when tunnel is not set
        timeout = Timeout(total=None)
        with HTTPConnectionPool(self.host, self.port, timeout=timeout) as pool:
            conn = pool._get_conn()
            try:
                with mock.patch.object(
                    conn, "_tunnel", create=True, return_value=None
                ) as conn_tunnel:
                    pool._make_request(conn, "GET", "/")
                assert not conn_tunnel.called
            finally:
                conn.close()

    def test_redirect_relative_url_no_deprecation(self) -> None:
        with HTTPConnectionPool(self.host, self.port) as pool:
            with warnings.catch_warnings():
                warnings.simplefilter("error", DeprecationWarning)
                pool.request("GET", "/redirect", fields={"target": "/"})

    def test_redirect(self) -> None:
        with HTTPConnectionPool(self.host, self.port) as pool:
            r = pool.request("GET", "/redirect", fields={"target": "/"}, redirect=False)
            assert r.status == 303

            r = pool.request("GET", "/redirect", fields={"target": "/"})
            assert r.status == 200
            assert r.data == b"Dummy server!"

    @mock.patch("urllib3.response.GzipDecoder.decompress")
    def test_no_decoding_with_redirect_when_preload_disabled(
        self, gzip_decompress: mock.MagicMock
    ) -> None:
        """
        Test that urllib3 does not attempt to decode a gzipped redirect
        response when `preload_content` is set to `False`.
        """

        with HTTPConnectionPool(self.host, self.port) as pool:
            # Three requests are expected: two redirects and one final / 200 OK.
            response = pool.request(
                "GET",
                "/redirect",
                fields={"target": "/redirect?compressed=true", "compressed": "true"},
                preload_content=False,
            )

        assert response.status == 200
        gzip_decompress.assert_not_called()

    def test_303_redirect_makes_request_lose_body(self) -> None:
        with HTTPConnectionPool(self.host, self.port) as pool:
            response = pool.request(
                "POST",
                "/redirect",
                fields={"target": "/headers_and_params", "status": "303 See Other"},
            )
        data = response.json()
        assert data["params"] == {}
        assert "Content-Type" not in HTTPHeaderDict(data["headers"])

    @pytest.mark.parametrize("chunked_via", ["kwarg", "header"])
    def test_303_redirect_makes_request_lose_body_framing(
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
        with HTTPConnectionPool(self.host, self.port) as pool:
            response = pool.request(
                "POST",
                "/redirect?target=/headers_and_params",
                body=iter([b"xxxxxxxx"]),
                headers=request_headers,
                **kw,
            )
        headers = HTTPHeaderDict(response.json()["headers"])
        assert "Transfer-Encoding" not in headers
        assert "Content-Length" not in headers

    def test_bad_connect(self) -> None:
        with HTTPConnectionPool("badhost.invalid", self.port) as pool:
            with pytest.raises(MaxRetryError) as e:
                pool.request("GET", "/", retries=5)
            assert type(e.value.reason) == NameResolutionError

    def test_keepalive(self) -> None:
        with HTTPConnectionPool(self.host, self.port, block=True, maxsize=1) as pool:
            r = pool.request("GET", "/keepalive?close=0")
            r = pool.request("GET", "/keepalive?close=0")

            assert r.status == 200
            assert pool.num_connections == 1
            assert pool.num_requests == 2

    def test_watcher_survives_socket_closed_meanwhile(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with HTTPConnectionPool(
            self.host, self.port, timeout=5, background_watch_delay=None
        ) as pool:
            assert pool.request("GET", "/").status == 200
            police = pool.pool
            assert police is not None
            conn = next(iter(police._registry.values()))
            conn._last_used_at = time.monotonic() - 2
            peeked = Event()

            def failed_peek(expect_frame: bool = False) -> bool:
                peeked.set()
                raise OSError(errno.EBADF, "Bad file descriptor")

            monkeypatch.setattr(conn, "peek_and_react", failed_peek)
            watcher = Thread(
                target=idle_conn_watch_task,
                args=(pool,),
                kwargs={"waiting_delay": 0.01, "keepalive_delay": None},
            )
            watcher.start()
            try:
                assert peeked.wait(5)
                deadline = time.monotonic() + 5
                while conn.sock is not None and time.monotonic() < deadline:
                    time.sleep(0.01)
                assert conn.sock is None
                assert watcher.is_alive()
            finally:
                pool._background_monitoring_stop.set()
                watcher.join(5)
            assert not watcher.is_alive()
            assert pool.request("GET", "/").status == 200

    @pytest.mark.parametrize("error", [AttributeError, ReferenceError])
    def test_watcher_returns_checkout_on_early_exit(
        self, monkeypatch: pytest.MonkeyPatch, error: type[Exception]
    ) -> None:
        with HTTPConnectionPool(
            self.host, self.port, timeout=5, background_watch_delay=None
        ) as pool:
            assert pool.request("GET", "/").status == 200
            police = pool.pool
            assert police is not None
            conn = next(iter(police._registry.values()))
            conn._last_used_at = time.monotonic() - 2
            iterators: list[typing.Generator[HTTPConnection, None, None]] = []
            iter_idle = police.iter_idle
            peek_and_react = conn.peek_and_react

            def retain_iterator() -> typing.Generator[HTTPConnection, None, None]:
                iterator = iter_idle()
                # PyPy may retain this generator until a later collection.
                iterators.append(iterator)
                return iterator

            def failed_peek() -> bool:
                raise error("connection changed during the idle check")

            monkeypatch.setattr(police, "iter_idle", retain_iterator)
            monkeypatch.setattr(conn, "peek_and_react", failed_peek)
            finished, cleanup = Event(), Event()

            def watch() -> None:
                try:
                    idle_conn_watch_task(pool, waiting_delay=0, keepalive_delay=None)
                finally:
                    finished.set()
                    cleanup.wait(5)
                    # Always unwind in the owner thread, including on regression.
                    for iterator in iterators:
                        iterator.close()

            watcher = Thread(target=watch)
            watcher.start()
            try:
                assert finished.wait(5)
                checkout_returned = not police._cursor
                iterator_closed = (
                    bool(iterators) and getattr(iterators[0], "gi_frame") is None
                )
            finally:
                cleanup.set()
                watcher.join(5)
            assert not watcher.is_alive()
            assert checkout_returned
            assert iterator_closed
            monkeypatch.setattr(conn, "peek_and_react", peek_and_react)
            assert pool.request("GET", "/").status == 200
            assert pool.num_connections == 1

    def test_keepalive_close(self) -> None:
        with HTTPConnectionPool(
            self.host, self.port, block=True, maxsize=1, timeout=2
        ) as pool:
            r = pool.request(
                "GET", "/keepalive?close=1", retries=0, headers={"Connection": "close"}
            )

            assert pool.num_connections == 1

            # The dummyserver will have responded with Connection:close,
            # and httplib will properly cleanup the socket.

            # We grab the HTTPConnection object straight from the Queue,
            # because _get_conn() is where the check & reset occurs
            assert pool.pool is not None
            conn = pool.pool.get()
            assert conn.sock is None  # type: ignore[union-attr]
            pool._put_conn(conn)  # type: ignore[arg-type]

            # Now with keep-alive
            r = pool.request(
                "GET",
                "/keepalive?close=0",
                retries=0,
                headers={"Connection": "keep-alive"},
            )

            # The dummyserver responded with Connection:keep-alive, the connection
            # persists.
            conn = pool.pool.get()
            assert conn.sock is not None  # type: ignore[union-attr]
            pool._put_conn(conn)  # type: ignore[arg-type]

            # Another request asking the server to close the connection. This one
            # should get cleaned up for the next request.
            r = pool.request(
                "GET", "/keepalive?close=1", retries=0, headers={"Connection": "close"}
            )

            assert r.status == 200

            conn = pool.pool.get()
            assert conn.sock is None  # type: ignore[union-attr]
            pool._put_conn(conn)  # type: ignore[arg-type]

            # Next request
            r = pool.request("GET", "/keepalive?close=0")

    def test_post_with_urlencode(self) -> None:
        with HTTPConnectionPool(self.host, self.port) as pool:
            data = {"banana": "hammock", "lol": "cat"}
            r = pool.request("POST", "/echo", fields=data, encode_multipart=False)
            assert r.data.decode("utf-8") == urlencode(data)

    def test_post_with_multipart(self) -> None:
        with HTTPConnectionPool(self.host, self.port) as pool:
            data = {"banana": "hammock", "lol": "cat"}
            r = pool.request("POST", "/echo", fields=data, encode_multipart=True)
            body = r.data.split(b"\r\n")

            encoded_data = encode_multipart_formdata(data)[0]
            expected_body = encoded_data.split(b"\r\n")

            # TODO: Get rid of extra parsing stuff when you can specify
            # a custom boundary to encode_multipart_formdata
            """
            We need to loop the return lines because a timestamp is attached
            from within encode_multipart_formdata. When the server echos back
            the data, it has the timestamp from when the data was encoded, which
            is not equivalent to when we run encode_multipart_formdata on
            the data again.
            """
            for i, line in enumerate(body):
                if line.startswith(b"--"):
                    continue

                assert body[i] == expected_body[i]

    def test_post_with_multipart__iter__(self) -> None:
        with HTTPConnectionPool(self.host, self.port) as pool:
            data = {"hello": "world"}
            r = pool.request(
                "POST",
                "/echo",
                fields=data,
                preload_content=False,
                multipart_boundary="boundary",
                encode_multipart=True,
            )

            chunks = [chunk for chunk in r]
            assert chunks == [
                b"--boundary\r\n",
                b'Content-Disposition: form-data; name="hello"\r\n',
                b"\r\n",
                b"world\r\n",
                b"--boundary--\r\n",
            ]

    def test_check_gzip(self) -> None:
        with HTTPConnectionPool(self.host, self.port) as pool:
            r = pool.request(
                "GET", "/encodingrequest", headers={"accept-encoding": "gzip"}
            )
            assert r.headers.get("content-encoding") == "gzip"
            assert r.data == b"hello, world!"

    def test_check_deflate(self) -> None:
        with HTTPConnectionPool(self.host, self.port) as pool:
            r = pool.request(
                "GET", "/encodingrequest", headers={"accept-encoding": "deflate"}
            )
            assert r.headers.get("content-encoding") == "deflate"
            assert r.data == b"hello, world!"

    def test_bad_decode(self) -> None:
        with HTTPConnectionPool(self.host, self.port) as pool:
            with pytest.raises(DecodeError):
                pool.request(
                    "GET",
                    "/encodingrequest",
                    headers={"accept-encoding": "garbage-deflate"},
                )

            with pytest.raises(DecodeError):
                pool.request(
                    "GET",
                    "/encodingrequest",
                    headers={"accept-encoding": "garbage-gzip"},
                )

    def test_connection_count(self) -> None:
        with HTTPConnectionPool(self.host, self.port, maxsize=1) as pool:
            pool.request("GET", "/")
            pool.request("GET", "/")
            pool.request("GET", "/")

            assert pool.num_connections == 1
            assert pool.num_requests == 3

    def test_connection_count_bigpool(self) -> None:
        with HTTPConnectionPool(self.host, self.port, maxsize=16) as http_pool:
            http_pool.request("GET", "/")
            http_pool.request("GET", "/")
            http_pool.request("GET", "/")

            assert http_pool.num_connections == 1
            assert http_pool.num_requests == 3

    def test_partial_response(self) -> None:
        with HTTPConnectionPool(self.host, self.port, maxsize=1) as pool:
            req_data = {"lol": "cat"}
            resp_data = urlencode(req_data).encode("utf-8")

            r = pool.request("GET", "/echo", fields=req_data, preload_content=False)

            assert r.read(5) == resp_data[:5]
            assert r.read() == resp_data[5:]
            assert (
                r.read() == b""
            )  # it should yield empty bytes, as we ended / closed the stream!

    def test_lazy_load_twice(self) -> None:
        # This test is sad and confusing. Need to figure out what's
        # going on with partial reads and socket reuse.

        with HTTPConnectionPool(
            self.host, self.port, block=True, maxsize=1, timeout=2
        ) as pool:
            payload_size = 1024 * 2
            first_chunk = 512

            boundary = "foo"

            req_data = {"count": "a" * payload_size}
            resp_data = encode_multipart_formdata(req_data, boundary=boundary)[0]

            req2_data = {"count": "b" * payload_size}
            resp2_data = encode_multipart_formdata(req2_data, boundary=boundary)[0]

            r1 = pool.request(
                "POST",
                "/echo",
                fields=req_data,
                multipart_boundary=boundary,
                preload_content=False,
            )

            assert r1.read(first_chunk) == resp_data[:first_chunk]

            try:
                r2 = pool.request(
                    "POST",
                    "/echo",
                    fields=req2_data,
                    multipart_boundary=boundary,
                    preload_content=False,
                    pool_timeout=0.001,
                )

                # This branch should generally bail here, but maybe someday it will
                # work? Perhaps by some sort of magic. Consider it a TODO.

                assert r2.read(first_chunk) == resp2_data[:first_chunk]

                assert r1.read() == resp_data[first_chunk:]
                assert r2.read() == resp2_data[first_chunk:]
                assert pool.num_requests == 2

            except EmptyPoolError:
                assert r1.read() == resp_data[first_chunk:]
                assert pool.num_requests == 1

            assert pool.num_connections == 1

    def test_release_conn_parameter(self) -> None:
        MAXSIZE = 5
        with HTTPConnectionPool(self.host, self.port, maxsize=MAXSIZE) as pool:
            assert pool.pool is not None
            assert pool.pool.qsize() == 0

            # Make request without releasing connection
            response = pool.request(
                "GET", "/", release_conn=False, preload_content=False
            )
            assert pool.pool.qsize() == 0
            assert response.read(1)
            assert pool.pool.qsize() == 0
            response.read()

    def test_dns_error(self) -> None:
        with HTTPConnectionPool(
            "thishostdoesnotexist.invalid", self.port, timeout=0.001
        ) as pool:
            with pytest.raises(MaxRetryError):
                pool.request("GET", "/test", retries=2)

    @pytest.mark.parametrize("char", [" ", "\r", "\n", "\x00"])
    def test_invalid_method_not_allowed(self, char: str) -> None:
        with pytest.raises(ProtocolError):
            with HTTPConnectionPool(self.host, self.port) as pool:
                pool.request("GET" + char, "/")

    def test_percent_encode_invalid_target_chars(self) -> None:
        with HTTPConnectionPool(self.host, self.port) as pool:
            r = pool.request("GET", "/echo_params?q=\r&k=\n \n")
            assert r.data == b"[('k', '\\n \\n'), ('q', '\\r')]"

    def test_source_address(self) -> None:
        for addr, is_ipv6 in VALID_SOURCE_ADDRESSES:
            if is_ipv6 and not HAS_IPV6_AND_DNS:
                warnings.warn("No IPv6 support: skipping.", NoIPv6Warning)
                continue
            with HTTPConnectionPool(
                self.host, self.port, source_address=addr, retries=False
            ) as pool:
                r = pool.request("GET", "/source_address")
                assert r.data == addr[0].encode()

    @pytest.mark.parametrize(
        "invalid_source_address, is_ipv6", INVALID_SOURCE_ADDRESSES
    )
    def test_source_address_error(
        self, invalid_source_address: tuple[str, int], is_ipv6: bool
    ) -> None:
        with HTTPConnectionPool(
            self.host, self.port, source_address=invalid_source_address, retries=False
        ) as pool:
            with pytest.raises(NewConnectionError):
                pool.request("GET", f"/source_address?{invalid_source_address}")

    def test_stream_keepalive(self) -> None:
        x = 2

        with HTTPConnectionPool(self.host, self.port) as pool:
            for _ in range(x):
                response = pool.request(
                    "GET",
                    "/chunked",
                    headers={"Connection": "keep-alive"},
                    preload_content=False,
                    retries=False,
                )
                for chunk in response.stream(amt=3):
                    assert chunk == b"123"

            assert pool.num_connections == 1
            assert pool.num_requests == x

    def test_chunked_gzip(self) -> None:
        with HTTPConnectionPool(self.host, self.port) as pool:
            response = pool.request(
                "GET", "/chunked_gzip", preload_content=False, decode_content=True
            )

            assert b"123" * 4 == response.read()

    def test_chunked_gzip_stream_amt_negative_one(self) -> None:
        # Regression test for https://github.com/jawah/urllib3.future/issues/364
        # ``stream(amt=-1)`` over a chunked gzip body must terminate.
        with HTTPConnectionPool(self.host, self.port) as pool:
            response = pool.request(
                "GET",
                "/chunked_gzip",
                preload_content=False,
                decode_content=True,
            )

            chunks: list[bytes] = []
            for chunk in response.stream(amt=-1):
                chunks.append(chunk)
                assert len(chunks) < 64

            assert b"".join(chunks) == b"123" * 4

    def test_cleanup_on_connection_error(self) -> None:
        """
        Test that connections are recycled to the pool on
        connection errors where no http response is received.
        """
        poolsize = 3
        with HTTPConnectionPool(
            self.host, self.port, maxsize=poolsize, block=True
        ) as http:
            assert http.pool is not None
            assert http.pool.qsize() == 0

            # force a connection error by supplying a non-existent
            # url. We won't get a response for this  and so the
            # conn won't be implicitly returned to the pool.
            with pytest.raises(MaxRetryError):
                http.request(
                    "GET",
                    "/redirect",
                    fields={"target": "/"},
                    release_conn=False,
                    retries=0,
                )

            r = http.request(
                "GET",
                "/redirect",
                fields={"target": "/"},
                release_conn=False,
                retries=1,
            )
            r.release_conn()

            # the pool should still contain poolsize elements
            assert http.pool.qsize() == 1

    def test_mixed_case_hostname(self) -> None:
        with HTTPConnectionPool("LoCaLhOsT", self.port) as pool:
            response = pool.request("GET", f"http://LoCaLhOsT:{self.port}/")
            assert response.status == 200

    def test_preserves_path_dot_segments(self) -> None:
        """ConnectionPool preserves dot segments in the URI"""
        with HTTPConnectionPool(self.host, self.port) as pool:
            response = pool.request("GET", "/echo_uri/seg0/../seg2")
            assert response.data == b"/echo_uri/seg0/../seg2"

    def test_default_user_agent_header(self) -> None:
        """ConnectionPool has a default user agent"""
        default_ua = _get_default_user_agent()
        custom_ua = "I'm not a web scraper, what are you talking about?"
        custom_ua2 = "Yet Another User Agent"
        with HTTPConnectionPool(self.host, self.port) as pool:
            # Use default user agent if no user agent was specified.
            r = pool.request("GET", "/headers")
            request_headers = r.json()
            assert request_headers.get("User-Agent") == _get_default_user_agent()

            # Prefer the request user agent over the default.
            headers = {"UsEr-AGENt": custom_ua}
            r = pool.request("GET", "/headers", headers=headers)
            request_headers = r.json()
            assert request_headers.get("User-Agent") == custom_ua

            # Do not modify pool headers when using the default user agent.
            pool_headers = {"foo": "bar"}
            pool.headers = pool_headers
            r = pool.request("GET", "/headers")
            request_headers = r.json()
            assert request_headers.get("User-Agent") == default_ua
            assert "User-Agent" not in pool_headers

            pool.headers.update({"User-Agent": custom_ua2})
            r = pool.request("GET", "/headers")
            request_headers = r.json()
            assert request_headers.get("User-Agent") == custom_ua2

    @pytest.mark.parametrize(
        "headers",
        [
            None,
            {},
            {"User-Agent": "key"},
            {"user-agent": "key"},
            {b"uSeR-AgEnT": b"key"},
            {b"user-agent": "key"},
        ],
    )
    @pytest.mark.parametrize("chunked", [True, False])
    def test_user_agent_header_not_sent_twice(
        self, headers: dict[str, str] | None, chunked: bool
    ) -> None:
        with HTTPConnectionPool(self.host, self.port) as pool:
            r = pool.request("GET", "/headers", headers=headers, chunked=chunked)
            request_headers = r.json()

            if not headers:
                assert request_headers["User-Agent"].startswith("urllib3.future/")
                assert "key" not in request_headers["User-Agent"]
            else:
                assert request_headers["User-Agent"] == "key"

    def test_no_user_agent_header(self) -> None:
        """ConnectionPool can suppress sending a user agent header"""
        custom_ua = "I'm not a web scraper, what are you talking about?"
        with HTTPConnectionPool(self.host, self.port) as pool:
            # Suppress user agent in the request headers.
            no_ua_headers = {"User-Agent": SKIP_HEADER}
            r = pool.request("GET", "/headers", headers=no_ua_headers)
            request_headers = r.json()
            assert "User-Agent" not in request_headers
            assert no_ua_headers["User-Agent"] == SKIP_HEADER

            # Suppress user agent in the pool headers.
            pool.headers = no_ua_headers
            r = pool.request("GET", "/headers")
            request_headers = r.json()
            assert "User-Agent" not in request_headers
            assert no_ua_headers["User-Agent"] == SKIP_HEADER

            # Request headers override pool headers.
            pool_headers = {"User-Agent": custom_ua}
            pool.headers = pool_headers
            r = pool.request("GET", "/headers", headers=no_ua_headers)
            request_headers = r.json()
            assert "User-Agent" not in request_headers
            assert no_ua_headers["User-Agent"] == SKIP_HEADER
            assert pool_headers.get("User-Agent") == custom_ua

    @pytest.mark.parametrize(
        "accept_encoding",
        [
            "Accept-Encoding",
            "accept-encoding",
            b"Accept-Encoding",
            b"accept-encoding",
            None,
        ],
    )
    @pytest.mark.parametrize(
        "user_agent", ["User-Agent", "user-agent", b"User-Agent", b"user-agent", None]
    )
    @pytest.mark.parametrize("chunked", [True, False])
    def test_skip_header(
        self,
        accept_encoding: str | None,
        user_agent: str | None,
        chunked: bool,
    ) -> None:
        headers = {}

        if accept_encoding is not None:
            headers[accept_encoding] = SKIP_HEADER

        if user_agent is not None:
            headers[user_agent] = SKIP_HEADER

        with HTTPConnectionPool(self.host, self.port) as pool:
            r = pool.request("GET", "/headers", headers=headers, chunked=chunked)
        request_headers = r.json()

        if accept_encoding is None:
            assert "Accept-Encoding" in request_headers
        else:
            assert accept_encoding not in request_headers

        if user_agent is None:
            assert "User-Agent" in request_headers
        else:
            assert user_agent not in request_headers

    @pytest.mark.parametrize("header", ["Content-Length", "content-length"])
    @pytest.mark.parametrize("chunked", [True, False])
    def test_skip_header_non_supported(self, header: str, chunked: bool) -> None:
        with HTTPConnectionPool(self.host, self.port) as pool:
            with pytest.raises(
                ValueError,
                match="urllib3.util.SKIP_HEADER only supports 'Accept-Encoding', 'Host', 'User-Agent'",
            ) as e:
                pool.request(
                    "GET", "/headers", headers={header: SKIP_HEADER}, chunked=chunked
                )
            # Ensure that the error message stays up to date with 'SKIP_HEADER_SUPPORTED_HEADERS'
            assert all(
                ("'" + header.title() + "'") in str(e.value)
                for header in SKIPPABLE_HEADERS
            )

    @pytest.mark.parametrize("chunked", [True, False])
    @pytest.mark.parametrize("pool_request", [True, False])
    @pytest.mark.parametrize("header_type", [dict, HTTPHeaderDict])
    def test_headers_not_modified_by_request(
        self,
        chunked: bool,
        pool_request: bool,
        header_type: type[dict[str, str] | HTTPHeaderDict],
    ) -> None:
        # Test that the .request*() methods of ConnectionPool and HTTPConnection
        # don't modify the given 'headers' structure, instead they should
        # make their own internal copies at request time.
        headers = header_type()
        headers["key"] = "val"

        with HTTPConnectionPool(self.host, self.port) as pool:
            pool.headers = headers
            if pool_request:
                pool.request("GET", "/headers", chunked=chunked)
            else:
                conn = pool._get_conn()
                conn.request("GET", "/headers", chunked=chunked)
                conn.close()

            assert pool.headers == {"key": "val"}
            assert isinstance(pool.headers, header_type)

        with HTTPConnectionPool(self.host, self.port) as pool:
            if pool_request:
                pool.request("GET", "/headers", headers=headers, chunked=chunked)
            else:
                conn = pool._get_conn()
                conn.request("GET", "/headers", headers=headers, chunked=chunked)
                conn.close()

            assert headers == {"key": "val"}

    def test_bytes_header(self) -> None:
        with HTTPConnectionPool(self.host, self.port) as pool:
            headers = {"User-Agent": "test header"}
            r = pool.request("GET", "/headers", headers=headers)
            request_headers = r.json()
            assert "User-Agent" in request_headers
            assert request_headers["User-Agent"] == "test header"

    def test_header_value_surrounding_whitespace(self) -> None:
        with HTTPConnectionPool(self.host, self.port) as pool:
            r = pool.request(
                "GET", "/headers", headers={"X-Metadata": " \t a   b   c \t "}
            )
            assert r.json()["X-Metadata"] == "a   b   c"

    @pytest.mark.parametrize(
        "user_agent, should_encode",
        [("Schönefeld/1.18.0", False), ("Schönefeld/1.18.0", True)],
    )
    def test_user_agent_non_ascii_user_agent(
        self, user_agent: str, should_encode: bool
    ) -> None:
        ua_value: str | bytes

        with HTTPConnectionPool(self.host, self.port, retries=False) as pool:
            if should_encode is False:
                ua_value = user_agent
            else:
                ua_value = user_agent.encode("iso-8859-1")
            r = pool.urlopen(
                "GET",
                "/headers",
                headers={"User-Agent": ua_value},  # type: ignore[dict-item]
            )
            request_headers = r.json()
            assert "User-Agent" in request_headers
            assert request_headers["User-Agent"] == "Schönefeld/1.18.0"

    def test_fake_multiplexed_connection(self) -> None:
        with HTTPConnectionPool(self.host, self.port, maxsize=3) as pool:
            promise_a = pool.request("GET", "/headers", multiplexed=True)
            assert not isinstance(promise_a, ResponsePromise)
            assert pool.num_connections == 1
            promise_b = pool.request("GET", "/headers", multiplexed=True)
            assert not isinstance(promise_b, ResponsePromise)
            assert pool.num_connections == 1


class TestRetry(HTTPDummyServerTestCase):
    def test_max_retry(self) -> None:
        with HTTPConnectionPool(self.host, self.port) as pool:
            with pytest.raises(MaxRetryError):
                pool.request("GET", "/redirect", fields={"target": "/"}, retries=0)

    def test_disabled_retry(self) -> None:
        """Disabled retries should disable redirect handling."""
        with HTTPConnectionPool(self.host, self.port) as pool:
            r = pool.request("GET", "/redirect", fields={"target": "/"}, retries=False)
            assert r.status == 303

            r = pool.request(
                "GET",
                "/redirect",
                fields={"target": "/"},
                retries=Retry(redirect=False),
            )
            assert r.status == 303

        with HTTPConnectionPool(
            "thishostdoesnotexist.invalid", self.port, timeout=0.001
        ) as pool:
            with pytest.raises(NameResolutionError):
                pool.request("GET", "/test", retries=False)

    def test_read_retries(self) -> None:
        """Should retry for status codes in the forcelist"""
        with HTTPConnectionPool(self.host, self.port) as pool:
            retry = Retry(read=1, status_forcelist=[418])
            resp = pool.request(
                "GET",
                "/successful_retry",
                headers={"test-name": "test_read_retries"},
                retries=retry,
            )
            assert resp.status == 200

    def test_read_total_retries(self) -> None:
        """HTTP response w/ status code in the forcelist should be retried"""
        with HTTPConnectionPool(self.host, self.port) as pool:
            headers = {"test-name": "test_read_total_retries"}
            retry = Retry(total=1, status_forcelist=[418])
            resp = pool.request(
                "GET", "/successful_retry", headers=headers, retries=retry
            )
            assert resp.status == 200

    def test_retries_wrong_forcelist(self) -> None:
        """HTTP response w/ status code not in forcelist shouldn't be retried"""
        with HTTPConnectionPool(self.host, self.port) as pool:
            retry = Retry(total=1, status_forcelist=[202])
            resp = pool.request(
                "GET",
                "/successful_retry",
                headers={"test-name": "test_wrong_forcelist"},
                retries=retry,
            )
            assert resp.status == 418

    def test_default_method_forcelist_retried(self) -> None:
        """urllib3 should retry methods in the default method forcelist"""
        with HTTPConnectionPool(self.host, self.port) as pool:
            retry = Retry(total=1, status_forcelist=[418])
            resp = pool.request(
                "OPTIONS",
                "/successful_retry",
                headers={"test-name": "test_default_forcelist"},
                retries=retry,
            )
            assert resp.status == 200

    def test_retries_wrong_method_list(self) -> None:
        """Method not in our allowed list should not be retried, even if code matches"""
        with HTTPConnectionPool(self.host, self.port) as pool:
            headers = {"test-name": "test_wrong_allowed_method"}
            retry = Retry(total=1, status_forcelist=[418], allowed_methods=["POST"])
            resp = pool.request(
                "GET", "/successful_retry", headers=headers, retries=retry
            )
            assert resp.status == 418

    def test_read_retries_unsuccessful(self) -> None:
        with HTTPConnectionPool(self.host, self.port) as pool:
            headers = {"test-name": "test_read_retries_unsuccessful"}
            resp = pool.request("GET", "/successful_retry", headers=headers, retries=1)
            assert resp.status == 418

    def test_retry_reuse_safe(self) -> None:
        """It should be possible to reuse a Retry object across requests"""
        with HTTPConnectionPool(self.host, self.port) as pool:
            headers = {"test-name": "test_retry_safe"}
            retry = Retry(total=1, status_forcelist=[418])
            resp = pool.request(
                "GET", "/successful_retry", headers=headers, retries=retry
            )
            assert resp.status == 200

        with HTTPConnectionPool(self.host, self.port) as pool:
            resp = pool.request(
                "GET", "/successful_retry", headers=headers, retries=retry
            )
            assert resp.status == 200

    def test_retry_return_in_response(self) -> None:
        with HTTPConnectionPool(self.host, self.port) as pool:
            headers = {"test-name": "test_retry_return_in_response"}
            retry = Retry(total=2, status_forcelist=[418])
            resp = pool.request(
                "GET", "/successful_retry", headers=headers, retries=retry
            )
            assert resp.status == 200
            assert resp.retries is not None
            assert resp.retries.total == 1
            assert resp.retries.history == (
                RequestHistory("GET", "/successful_retry", None, 418, None),
            )

    def test_retry_redirect_history(self) -> None:
        with HTTPConnectionPool(self.host, self.port) as pool:
            resp = pool.request("GET", "/redirect", fields={"target": "/"})
            assert resp.status == 200
            assert resp.retries is not None
            assert resp.retries.history == (
                RequestHistory("GET", "/redirect?target=%2F", None, 303, "/"),
            )

    def test_multi_redirect_history(self) -> None:
        with HTTPConnectionPool(self.host, self.port) as pool:
            r = pool.request(
                "GET",
                "/multi_redirect",
                fields={"redirect_codes": "303,302,200"},
                redirect=False,
            )
            assert r.status == 303
            assert r.retries is not None
            assert r.retries.history == tuple()

        with HTTPConnectionPool(self.host, self.port) as pool:
            r = pool.request(
                "GET",
                "/multi_redirect",
                retries=10,
                fields={"redirect_codes": "303,302,301,307,302,200"},
            )
            assert r.status == 200
            assert r.data == b"Done redirecting"

            expected = [
                (303, "/multi_redirect?redirect_codes=302,301,307,302,200"),
                (302, "/multi_redirect?redirect_codes=301,307,302,200"),
                (301, "/multi_redirect?redirect_codes=307,302,200"),
                (307, "/multi_redirect?redirect_codes=302,200"),
                (302, "/multi_redirect?redirect_codes=200"),
            ]
            assert r.retries is not None
            actual = [
                (history.status, history.redirect_location)
                for history in r.retries.history
            ]
            assert actual == expected


class TestRetryAfter(HTTPDummyServerTestCase):
    def test_retry_after(self) -> None:
        # Request twice in a second to get a 429 response.
        with HTTPConnectionPool(self.host, self.port) as pool:
            r = pool.request(
                "GET",
                "/retry_after",
                fields={"status": "429 Too Many Requests"},
                retries=False,
            )
            r = pool.request(
                "GET",
                "/retry_after",
                fields={"status": "429 Too Many Requests"},
                retries=False,
            )
            assert r.status == 429

            r = pool.request(
                "GET",
                "/retry_after",
                fields={"status": "429 Too Many Requests"},
                retries=True,
            )
            assert r.status == 200

            # Request twice in a second to get a 503 response.
            r = pool.request(
                "GET",
                "/retry_after",
                fields={"status": "503 Service Unavailable"},
                retries=False,
            )
            r = pool.request(
                "GET",
                "/retry_after",
                fields={"status": "503 Service Unavailable"},
                retries=False,
            )
            assert r.status == 503

            r = pool.request(
                "GET",
                "/retry_after",
                fields={"status": "503 Service Unavailable"},
                retries=True,
            )
            assert r.status == 200

            # Ignore Retry-After header on status which is not defined in
            # Retry.RETRY_AFTER_STATUS_CODES.
            r = pool.request(
                "GET",
                "/retry_after",
                fields={"status": "418 I'm a teapot"},
                retries=True,
            )
            assert r.status == 418

    def test_redirect_after(self) -> None:
        with HTTPConnectionPool(self.host, self.port) as pool:
            r = pool.request("GET", "/redirect_after", retries=False)
            assert r.status == 303

            t = time.perf_counter()
            r = pool.request("GET", "/redirect_after")
            assert r.status == 200
            delta = time.perf_counter() - t
            assert delta >= 1 - TIMEOUT_TOLERANCE

            t = time.perf_counter()
            timestamp = time.time() + 2
            r = pool.request("GET", "/redirect_after?date=" + str(timestamp))
            assert r.status == 200
            delta = time.perf_counter() - t
            assert delta >= 1 - TIMEOUT_TOLERANCE

            # Retry-After is past
            t = time.perf_counter()
            timestamp = time.time() - 1
            r = pool.request("GET", "/redirect_after?date=" + str(timestamp))
            delta = time.perf_counter() - t
            assert r.status == 200
            assert delta < 1 + TIMEOUT_TOLERANCE


class TestFileBodiesOnRetryOrRedirect(HTTPDummyServerTestCase):
    def test_retries_put_filehandle(self) -> None:
        """HTTP PUT retry with a file-like object should not timeout"""
        with HTTPConnectionPool(self.host, self.port, timeout=0.1) as pool:
            retry = Retry(total=3, status_forcelist=[418])
            # httplib reads in 8k chunks; use a larger content length
            content_length = 65535
            data = b"A" * content_length
            uploaded_file = io.BytesIO(data)
            headers = {
                "test-name": "test_retries_put_filehandle",
                "Content-Length": str(content_length),
            }
            resp = pool.urlopen(
                "PUT",
                "/successful_retry",
                headers=headers,
                retries=retry,
                body=uploaded_file,
                assert_same_host=False,
                redirect=False,
            )
            assert resp.status == 200

    def test_redirect_put_file(self) -> None:
        """PUT with file object should work with a redirection response"""
        with HTTPConnectionPool(self.host, self.port, timeout=0.1) as pool:
            retry = Retry(total=3, status_forcelist=[418])
            # httplib reads in 8k chunks; use a larger content length
            content_length = 65535
            data = b"A" * content_length
            uploaded_file = io.BytesIO(data)
            headers = {
                "test-name": "test_redirect_put_file",
                "Content-Length": str(content_length),
            }
            url = "/redirect?target=/echo&status=307"
            resp = pool.urlopen(
                "PUT",
                url,
                headers=headers,
                retries=retry,
                body=uploaded_file,
                assert_same_host=False,
                redirect=True,
            )
            assert resp.status == 200
            assert resp.data == data

    @pytest.mark.parametrize("status", [307, 308])
    @pytest.mark.parametrize("offset", [0, 7])
    def test_file_redirect_preserves_offset(
        self,
        tmp_path: Path,
        status: int,
        offset: int,
    ) -> None:
        payload = b"prefix:" + b"0123456789abcdef" * 8192 + b"tail"
        path = tmp_path / "upload.bin"
        path.write_bytes(payload)
        with path.open("rb") as file:
            file.seek(offset)
            body = file
            with HTTPConnectionPool(self.host, self.port, timeout=5) as pool:
                resp = pool.request(
                    "PUT", f"/redirect?target=/echo&status={status}", body=body
                )
                assert resp.status == 200
                assert resp.data == payload[offset:]
                assert resp.retries is not None
                assert len(resp.retries.history) == 1
                assert resp.retries.history[0].status == status
                assert body.tell() == len(payload)

    def test_redirect_with_failed_tell(self) -> None:
        """Abort request if failed to get a position from tell()"""

        class BadTellObject(io.BytesIO):
            def tell(self) -> typing.NoReturn:
                raise OSError

        body = BadTellObject(b"the data")
        # A 307 keeps the body, so it has to be rewound for the redirect.
        url = "/redirect?target=/successful_retry&status=307"
        # httplib uses fileno if Content-Length isn't supplied,
        # which is unsupported by BytesIO.
        headers = {"Content-Length": "8"}
        with HTTPConnectionPool(self.host, self.port, timeout=0.1) as pool:
            with pytest.raises(
                UnrewindableBodyError, match="Unable to record file position for"
            ):
                pool.urlopen("PUT", url, headers=headers, body=body)

    def test_303_redirect_with_failed_tell(self) -> None:
        """A 303 drops the body, so it never needs to be rewound"""

        class BadTellObject(io.BytesIO):
            def tell(self) -> typing.NoReturn:
                raise OSError

        body = BadTellObject(b"the data")
        url = "/redirect?target=/echo"
        # httplib uses fileno if Content-Length isn't supplied,
        # which is unsupported by BytesIO.
        headers = {"Content-Length": "8"}
        with HTTPConnectionPool(self.host, self.port, timeout=LONG_TIMEOUT) as pool:
            resp = pool.urlopen("PUT", url, headers=headers, body=body)
        assert resp.status == 200
        assert resp.data == b""


class TestRetryPoolSize(HTTPDummyServerTestCase):
    def test_pool_size_retry(self) -> None:
        retries = Retry(total=1, raise_on_status=False, status_forcelist=[404])
        with HTTPConnectionPool(
            self.host, self.port, maxsize=10, retries=retries, block=True
        ) as pool:
            pool.urlopen("GET", "/not_found", preload_content=False)
            assert pool.num_connections == 1


class TestRedirectPoolSize(HTTPDummyServerTestCase):
    def test_pool_size_redirect(self) -> None:
        retries = Retry(
            total=1, raise_on_status=False, status_forcelist=[404], redirect=True
        )
        with HTTPConnectionPool(
            self.host, self.port, maxsize=10, retries=retries, block=True
        ) as pool:
            pool.urlopen("GET", "/redirect", preload_content=False)
            assert pool.num_connections == 1


class TestControlledTrafficPolice(HTTPDummyServerTestCase):
    def test_handoff_after_wait_timeout_preserves_connection(self) -> None:
        timed_out, resume_wait = Event(), Event()

        class PausedTimeout(Event):
            def wait(self, timeout: float | None = None) -> bool:
                ready = super().wait(timeout)
                if not ready:
                    # Model descheduling after the OS wait times out, before get()
                    # can reacquire its lock and inspect the handoff.
                    timed_out.set()
                    assert resume_wait.wait(10)
                return ready

        with ObservedPool(
            self.host_alt,
            self.port,
            maxsize=1,
            block=True,
            timeout=5,
            retries=False,
            background_watch_delay=None,
        ) as pool:
            assert pool.request("GET", "/").status == 200
            police = pool.pool
            assert isinstance(police, ObservedTrafficPolice)
            assert police.get() is not None
            police.signal_event_factory = PausedTimeout
            with ThreadPoolExecutor(1) as executor:
                waiting = executor.submit(pool.request, "GET", "/", pool_timeout=0.01)
                try:
                    assert timed_out.wait(10)
                    police.release()
                    resume_wait.set()
                    assert waiting.result(10).status == 200
                    assert not police._signals
                    assert not police._cursor
                    assert pool.request("GET", "/after", pool_timeout=0.1).status == 200
                finally:
                    police.signal_event_factory = None
                    resume_wait.set()
                    police.release()

    @pytest.mark.parametrize("action", ["release", "kill", "timeout"])
    def test_queued_request_recovers(self, action: str) -> None:
        with ObservedPool(
            self.host_alt,
            self.port,
            maxsize=1,
            block=True,
            timeout=5,
            retries=False,
            background_watch_delay=None,
        ) as pool:
            assert pool.request("GET", "/").status == 200
            police = pool.pool
            assert isinstance(police, ObservedTrafficPolice)
            conn = police.get()
            assert conn is not None
            queued = police.checkpoints["queued"] = Event()
            with ThreadPoolExecutor(1) as executor:
                waiting = executor.submit(
                    pool.request,
                    "GET",
                    "/",
                    pool_timeout=0.01 if action == "timeout" else 5,
                )
                try:
                    assert queued.wait(10), "The request never registered its waiter"
                    if action == "timeout":
                        with pytest.raises(EmptyPoolError):
                            waiting.result(10)
                        police.release()
                    else:
                        if action == "kill":
                            police.kill(conn)
                        else:
                            police.release()
                        assert waiting.result(10).status == 200
                    assert pool.request("GET", "/after", pool_timeout=0.1).status == 200
                    assert not police._signals
                    assert not police._cursor
                finally:
                    police.release()

    @pytest.mark.parametrize("action", ["release", "kill", "timeout"])
    def test_queued_response_reader(self, action: str) -> None:
        with ObservedPool(
            self.host_alt,
            self.port,
            maxsize=1,
            block=True,
            timeout=5,
            retries=False,
            background_watch_delay=None,
        ) as pool:
            response = pool.request(
                "POST", "/echo", body=b"body", preload_content=False
            )
            police = pool.pool
            assert isinstance(police, ObservedTrafficPolice)
            conn = response.connection
            assert conn is not None
            if not police.busy:
                assert police.locate(response) is conn
            queued = police.checkpoints["queued"] = Event()

            def read() -> bytes:
                with police.borrow(
                    response, timeout=0.01 if action == "timeout" else 5
                ):
                    return response.read()

            with ThreadPoolExecutor(1) as executor:
                waiting = executor.submit(read)
                try:
                    assert queued.wait(10)
                    if action == "timeout":
                        with pytest.raises(TimeoutError):
                            waiting.result(10)
                        assert not police._signals
                        assert response.read() == b"body"
                    elif action == "kill":
                        police.kill(conn)
                        with pytest.raises(UnavailableTraffic):
                            waiting.result(10)
                    else:
                        police.release()
                        assert waiting.result(10) == b"body"
                    response.close()
                    assert pool.request("GET", "/after", pool_timeout=0.1).status == 200
                    assert not police._cursor and not police._signals
                finally:
                    police.release()
                    response.close()


class PoolChecks:
    def make_pool(self: Any, **kwargs: Any) -> Any:
        tls = self.scheme == "https"
        cls = HTTPSConnectionPool if tls else HTTPConnectionPool
        if tls:
            kwargs["ca_certs"] = DEFAULT_CA
        return cls(
            self.host,
            self.port,
            timeout=5,
            retries=False,
            background_watch_delay=None,
            disabled_svn={HttpVersion.h2, HttpVersion.h3},
            **kwargs,
        )

    def test_direct_checkout_happy_eyeballs_preserves_options(
        self: Any,
    ) -> None:
        # Exercise opaque ECH forwarding without submitting an unsupported
        # configuration to the TLS backend (rtls rejects it).
        ech = b"\x00\x05\xff\xff\x00\x01x" if self.scheme == "http" else None
        resolver = InMemoryResolver(
            "localhost:127.0.0.2", "localhost:127.0.0.1", ech_config=ech
        )
        cache: dict[Any, Any] = {}
        pool = self.make_pool(
            resolver=resolver,
            happy_eyeballs=True,
            source_address=("127.0.0.1", 0),
            preemptive_quic_cache=cache,
        )
        conn = None
        try:
            conn = pool._get_conn()
            assert conn.sock is not None
            raw_socket = conn.sock
            assert raw_socket.getsockname()[0] == "127.0.0.1"
            records = conn._resolver.getaddrinfo(
                "localhost",
                self.port,
                socket.AF_INET,
                socket.SOCK_STREAM,
            )
            assert records[0][3] == (ech or "")
            assert conn._preemptive_quic_cache is cache
            conn.request("GET", "/")
            response = conn.getresponse()
            assert response.status == 200
            response.read()
            pool._put_conn(conn)
            assert self.host in repr(pool)
        finally:
            pool.close()
        assert "Closed" in repr(pool)
        with pytest.raises(ClosedPoolError):
            pool._get_conn()
        assert conn is not None
        pool._put_conn(conn)
        assert conn.sock is None

    @pytest.mark.parametrize("phase", ["response", "promise", "error", "unavailable"])
    def test_close_between_request_and_result(self: Any, phase: str) -> None:
        pool = self.make_pool()
        base: Any = pool.ConnectionCls

        def sync_request(conn: Any, *args: Any, **kwargs: Any) -> Any:
            result = base.request(conn, *args, **kwargs)
            pool.close()
            if phase == "unavailable":
                raise UnavailableTraffic("pool was closed")
            if phase == "error":
                raise ValueError("backend state disappeared")
            return result

        pool.ConnectionCls = type(
            "ClosingConnection",
            (base,),
            {
                "request": sync_request,
            },
        )
        try:
            with pytest.raises(ClosedPoolError):
                pool.request("GET", "/", multiplexed=phase == "promise")
        finally:
            pool.close()


class TestHTTPPoolEdges(PoolChecks, HTTPDummyServerTestCase):
    def test_happy_eyeballs_closes_a_connected_loser(self) -> None:
        connected, finish, stopped = Event(), Event(), Event()
        created: list[Any] = []

        class Resolver(InMemoryResolver):
            def getaddrinfo(self, *args: Any, **kwargs: Any) -> Any:
                return super().getaddrinfo(*args, **kwargs) * 2

        class Connection(HTTPConnection):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                created.append(self)

            def connect(self) -> None:
                if self is not created[0]:
                    assert connected.wait(5)
                super().connect()
                if self is created[0]:
                    connected.set()
                    try:
                        assert finish.wait(10)
                    finally:
                        stopped.set()

        resolver = Resolver("localhost:127.0.0.1")
        pool = self.make_pool(resolver=resolver, happy_eyeballs=True)
        pool.ConnectionCls = Connection
        try:
            response = pool.request("GET", "/")
            assert response.status == 200
            assert len(created) == 2 and created[0].sock is None
        finally:
            finish.set()
            assert stopped.wait(5)
            pool.close()


class TestHTTPSPoolEdges(PoolChecks, HTTPSDummyServerTestCase):
    pass


@pytest.mark.parametrize("http2_peer", ["ignore-ping"], indirect=True)
def test_checkout_retires_an_unanswered_ping(
    http2_peer: HTTP2Peer,
) -> None:
    pool: Any = HTTPSConnectionPool(
        "localhost",
        http2_peer.port,
        ca_certs=DEFAULT_CA,
        resolver="in-memory://default?hosts=localhost:127.0.0.1",
        disabled_svn={HttpVersion.h11, HttpVersion.h3},
        timeout=5,
        retries=False,
        background_watch_delay=None,
    )
    try:
        assert pool.request("GET", "/").status == 200
        conn = next(iter(pool.pool._registry.values()))
        old_socket = conn.sock
        conn.ping()
        http2_peer.pings.get(True, 5)
        assert pool.request("GET", "/next").status == 200
        assert conn.sock is not old_socket
    finally:
        pool.close()


@pytest.mark.parametrize("blind", [False, True])
@pytest.mark.parametrize("failure", ["socket", "ssl", "would-block", "timeout"])
def test_deferred_response_errors_are_normalized(
    http2_peer: HTTP2Peer,
    blind: bool,
    failure: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool: Any = HTTPSConnectionPool(
        "localhost",
        http2_peer.port,
        ca_certs=DEFAULT_CA,
        resolver="in-memory://default?hosts=localhost:127.0.0.1",
        disabled_svn={HttpVersion.h11, HttpVersion.h3},
        timeout=5,
        retries=False,
        background_watch_delay=None,
    )
    error = {
        "socket": OSError("injected read failure"),
        "ssl": ssl.SSLError("bad record"),
        "would-block": BlockingIOError(errno.EAGAIN, "injected would-block"),
        "timeout": socket.timeout("timed out"),
    }[failure]
    expected = {
        "socket": ProtocolError,
        "ssl": SSLError,
        "would-block": ReadTimeoutError,
        "timeout": ReadTimeoutError,
    }[failure]
    conn = None
    try:
        promise = pool.request("GET", "/", multiplexed=True)
        conn = next(iter(pool.pool._registry.values()))
        sock = conn.sock
        receive = type(sock).recv
        failed = False

        def fail_once(current: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal failed
            if current is sock and not failed:
                failed = True
                raise error
            return receive(current, *args, **kwargs)

        with monkeypatch.context() as io:
            io.setattr(type(sock), "recv", fail_once)
            with pytest.raises(expected):
                pool.get_response(**({} if blind else {"promise": promise}))
        assert failed
        # The injected exception did not consume or alter the actual peer reply.
        assert pool.get_response(promise=promise).status == 200
    finally:
        if conn is not None:
            conn.close()
        pool.close()


@pytest.mark.parametrize(
    "failure",
    ["close-promise", "read-timeout", "read-error", "write-error", "write-eprototype"],
)
def test_pool_error_boundaries_after_sending_request(
    http2_peer: HTTP2Peer,
    failure: str,
) -> None:
    pool: Any = HTTPSConnectionPool(
        "localhost",
        http2_peer.port,
        ca_certs=DEFAULT_CA,
        resolver="in-memory://default?hosts=localhost:127.0.0.1",
        disabled_svn={HttpVersion.h11, HttpVersion.h3},
        timeout=5,
        retries=False,
        background_watch_delay=None,
    )
    base: Any = pool.ConnectionCls
    observed = False

    def sync_request(conn: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal observed
        result = base.request(conn, *args, **kwargs)
        deadline = time.monotonic() + 5
        while not conn._protocol.has_pending_event(stream_id=result.stream_id):
            assert time.monotonic() < deadline, "Peer response did not arrive"
            conn.peek_and_react(expect_frame=True)
        observed = True
        if failure == "close-promise":
            pool.close()
        elif failure.startswith("write-"):
            raise OSError(
                errno.EPROTOTYPE if failure == "write-eprototype" else errno.EIO,
                "injected write failure",
            )
        return result

    def read_error() -> None:
        if failure == "read-timeout":
            raise socket.timeout("injected read timeout")
        if failure == "read-error":
            raise OSError(errno.EIO, "injected read failure")

    def sync_getresponse(conn: Any, *args: Any, **kwargs: Any) -> Any:
        read_error()
        return base.getresponse(conn, *args, **kwargs)

    pool.ConnectionCls = type(
        "FailingConnection",
        (base,),
        {
            "request": sync_request,
            "getresponse": sync_getresponse,
        },
    )
    try:
        if failure == "write-eprototype":
            assert pool.request("GET", "/").status == 200
        else:
            expected = (
                ClosedPoolError
                if failure == "close-promise"
                else ReadTimeoutError
                if failure == "read-timeout"
                else ProtocolError
            )
            with pytest.raises(expected):
                pool.request("GET", "/", multiplexed=failure == "close-promise")
        assert observed
    finally:
        pool.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("cache", [False, True])
@pytest.mark.parametrize(
    "scenario",
    ["plain", "gzip", "raw-gzip", "empty", "invalid-gzip", "truncated", "stalled"],
)
async def test_live_retry_body(cache: bool, scenario: str, retry_server: Any) -> None:
    observed = []
    errors = {
        "invalid-gzip": DecodeError,
        "truncated": ProtocolError,
        "stalled": ReadTimeoutError,
    }
    async with retry_server(scenario) as (port, payload, _, requests):

        class BodyRetry(Retry):
            def get_retry_after(self, response: HTTPResponse) -> float | None:
                assert response._pool is not None and response._pool.pool is not None
                assert not response._pool.pool.busy
                observed.append(response.data if cache else response._body)
                return None

            async def async_get_retry_after(
                self, response: AsyncHTTPResponse
            ) -> float | None:
                assert response._pool is not None and response._pool.pool is not None
                assert not response._pool.pool.busy
                observed.append(await response.data if cache else response._body)
                return None

        retry = BodyRetry(total=1, status_forcelist=[503], cache_response_body=cache)

        def run_sync() -> None:
            with HTTPConnectionPool(
                "127.0.0.1", port, maxsize=1, timeout=Timeout(connect=5, read=0.2)
            ) as pool:
                if cache and scenario in errors:
                    with pytest.raises(errors[scenario]):
                        pool.urlopen("GET", "/", retries=retry, preload_content=False)
                    assert not pool.pool.busy  # type: ignore[union-attr]
                    response = pool.urlopen("GET", "/", retries=False)
                else:
                    response = pool.urlopen(
                        "GET",
                        "/",
                        retries=retry,
                        preload_content=False,
                        decode_content=scenario != "raw-gzip",
                    )
                assert response.data == b"ok"

        await asyncio.get_running_loop().run_in_executor(None, run_sync)
        assert len(requests) == 2
        assert observed == (
            [] if cache and scenario in errors else [payload if cache else None]
        )
        if scenario in ("plain", "gzip", "raw-gzip", "empty"):
            assert requests[0] == requests[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("http2", [False, True])
@pytest.mark.parametrize("scenario", ["plain", "gzip", "empty"])
async def test_retry_exhaustion_drains_body_and_reuses_connection(
    http2: bool, scenario: str, retry_server: Any
) -> None:
    observed: list[typing.Any] = []

    class ObserveRetry(Retry):
        def increment(self, *args: typing.Any, **kwargs: typing.Any) -> Retry:
            response = kwargs.get("response")
            if response is not None:
                assert response._body is None
                observed.append(response)
            return super().increment(*args, **kwargs)

    async with retry_server(scenario, http2=http2) as (port, _, _, requests):
        url = f"{'https' if http2 else 'http'}://localhost:{port}/"
        options: dict[str, typing.Any] = dict(
            # The fixture listens on IPv4; localhost's IPv6 port may belong to another test.
            resolver="in-memory://default?hosts=localhost:127.0.0.1",
            maxsize=1,
            block=True,
            timeout=5,
            ca_certs=DEFAULT_CA,
            disabled_svn={HttpVersion.h3},
            background_watch_delay=None,
        )
        retry = ObserveRetry(total=0, status_forcelist=[503], cache_response_body=False)
        request_options: dict[str, typing.Any] = dict(
            retries=retry, preload_content=False, multiplexed=http2
        )

        def run_sync() -> None:
            with PoolManager(**options) as manager:
                with pytest.raises(MaxRetryError):
                    result = manager.urlopen("GET", url, **request_options)
                    if http2:
                        assert isinstance(result, ResponsePromise)
                        manager.get_response(promise=result)
                assert len(observed) == 1 and observed[0].closed
                assert observed[0]._body is None
                response = manager.urlopen("GET", url, retries=False)
                assert response.data == b"ok"
                assert response.version == (20 if http2 else 11)

        await asyncio.get_running_loop().run_in_executor(None, run_sync)
        assert len(requests) == 2
        assert requests[0] == requests[1]
