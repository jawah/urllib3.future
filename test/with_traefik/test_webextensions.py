from __future__ import annotations

import time
from random import Random

import pytest

from urllib3 import HttpVersion, PoolManager, Timeout
from urllib3.backend.hface import _HAS_HTTP3_SUPPORT
from urllib3.contrib.webextensions import (
    FastWebSocketExtensionFromHTTP,
    RawExtensionFromHTTP,
    ServerSideEventExtensionFromHTTP,
    WebSocketExtensionFromHTTP,
    WebSocketExtensionFromMultiplexedHTTP,
)
from urllib3.exceptions import ReadTimeoutError, URLSchemeUnknown

from .. import TIMEOUT_TOLERANCE, notWindows
from . import TraefikTestCase


WebSocketExtension = (
    WebSocketExtensionFromHTTP
    if WebSocketExtensionFromHTTP is not None
    else FastWebSocketExtensionFromHTTP
)


class TestWebExtensions(TraefikTestCase):
    @notWindows()  # The Windows stack does not provide the HAProxy RFC 8441 endpoint.
    @pytest.mark.skipif(
        WebSocketExtensionFromMultiplexedHTTP is None, reason="test requires wsproto"
    )
    @pytest.mark.parametrize("use_scheme", [False, True])
    def test_http2_only_extension_with_deferred_response(
        self, use_scheme: bool
    ) -> None:
        from urllib3 import ResponsePromise

        class HTTP2WebSocket(WebSocketExtensionFromMultiplexedHTTP):
            @staticmethod
            def implementation() -> str:
                return "test-h2-only"

            @staticmethod
            def supported_svn() -> set[HttpVersion]:
                return {HttpVersion.h2}

        with PoolManager(
            resolver=self.test_resolver,
            ca_certs=self.ca_authority,
            disabled_svn={HttpVersion.h3},
            timeout=5,
            retries=False,
        ) as manager:
            target_url = self.https_haproxy_url
            if use_scheme:
                target_url = target_url.replace("https://", "wss+test-h2-only://")
            promise = manager.urlopen(
                "GET",
                target_url + "/websocket/echo",
                extension=None if use_scheme else HTTP2WebSocket(),
                multiplexed=True,
            )
            assert isinstance(promise, ResponsePromise)
            response = manager.get_response(promise=promise)
            assert response is not None
            assert response.status == 200 and response.version == 20
            assert response.extension is not None
            assert response.extension.supported_svn() == {HttpVersion.h2}
            response.extension.send_payload("HTTP/2 extension")
            assert response.extension.next_payload() == "HTTP/2 extension"
            response.extension.close()
            normal = manager.urlopen("GET", self.https_haproxy_url + "/get")
            assert normal.status == 200 and normal.version == 20
            assert manager.connection_pool_kw["disabled_svn"] == {HttpVersion.h3}

    def test_unknown_implementation(self) -> None:
        target_url = self.https_url
        target_url = target_url.replace("https://", "wss+wzproto://")

        with PoolManager(resolver=self.test_resolver, ca_certs=self.ca_authority) as pm:
            with pytest.raises(URLSchemeUnknown):
                pm.urlopen("GET", target_url + "/websocket/echo")

    @pytest.mark.skipif(
        WebSocketExtension is None, reason="test requires a WebSocket backend"
    )
    @pytest.mark.parametrize(
        "target_protocol",
        [
            "wss",
            "ws",
        ],
    )
    def test_basic_websocket_automated(self, target_protocol: str) -> None:
        """
        This scenario verify the fundamentals around WebSocket as most
        users will do.
        """
        target_url = self.https_url if target_protocol == "wss" else self.http_url
        target_url = (
            target_url.replace("https://", "wss://")
            if target_protocol == "wss"
            else target_url.replace("http://", "ws://")
        )

        with PoolManager(resolver=self.test_resolver, ca_certs=self.ca_authority) as pm:
            resp = pm.urlopen("GET", target_url + "/websocket/echo")

            # The response ends with a "101 Switching Protocol"!
            assert resp.status == 101

            # The HTTP extension should be automatically loaded!
            assert resp.extension is not None

            # This response should not have a body, therefore don't try to read from
            # socket in there!
            assert resp.data == b""
            assert resp.read() == b""

            # The extension should use the available WebSocket backend.
            assert isinstance(resp.extension, WebSocketExtension)

            # send two example payloads, one of type string, one of type bytes.
            resp.extension.send_payload("Hello World!")
            resp.extension.send_payload(b"Foo Bar Baz!")

            # they should be echoed in order.
            assert resp.extension.next_payload() == "Hello World!"
            assert resp.extension.next_payload() == b"Foo Bar Baz!"

            # gracefully close the sub protocol.
            resp.extension.close()

    @pytest.mark.skipif(
        WebSocketExtensionFromHTTP is None, reason="test requires wsproto"
    )
    @pytest.mark.parametrize(
        "target_protocol",
        [
            "https",
            "http",
        ],
    )
    def test_basic_websocket_manual(self, target_protocol: str) -> None:
        """
        Users shall be capable of negotiating WebSocket manually. Therefore
        urllib3-future wouldn't know it's about WebSocket and would return an
        agnostic HTTP extension (direct stream access I/O). Leaving the
        protocol part to the user capable hands!
        """
        target_url = self.https_url if target_protocol == "https" else self.http_url
        import wsproto

        with PoolManager(
            disabled_svn={HttpVersion.h2, HttpVersion.h3},
            resolver=self.test_resolver,
            ca_certs=self.ca_authority,
        ) as pm:
            protocol = wsproto.WSConnection(wsproto.connection.CLIENT)

            raw_data_to_socket = protocol.send(
                wsproto.events.Request("example.com", "/")
            )

            raw_headers = raw_data_to_socket.split(b"\r\n")[2:-2]
            request_headers: dict[str, str] = {}

            for raw_header in raw_headers:
                k, v = raw_header.decode().split(": ")
                request_headers[k.lower()] = v

            resp = pm.urlopen(
                "GET",
                target_url + "/websocket/echo",
                headers=request_headers,
            )

            # The response ends with a "101 Switching Protocol"!
            assert resp.status == 101

            # The HTTP extension should be automatically loaded!
            assert resp.extension is not None

            # This response should not have a body, therefore don't try to read from
            # socket in there!
            assert resp.data == b""
            assert resp.read() == b""

            # the extension here should be RawExtensionFromHTTP
            assert isinstance(resp.extension, RawExtensionFromHTTP)

            fake_http_response = b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"

            fake_http_response += b"Sec-Websocket-Accept: "

            accept_token: str | None = resp.headers.get("Sec-Websocket-Accept")

            assert accept_token is not None

            fake_http_response += accept_token.encode() + b"\r\n\r\n"

            protocol.receive_data(fake_http_response)

            next(protocol.events())  # just remove the "Accept" event from queue!

            # send two example payloads, one of type string, one of type bytes.
            resp.extension.send_payload(
                protocol.send(wsproto.events.TextMessage("Hello World!"))
            )
            resp.extension.send_payload(
                protocol.send(wsproto.events.BytesMessage(b"Foo Bar Baz!"))
            )

            protocol.receive_data(resp.extension.next_payload())

            # they should be echoed in order.
            event_a = next(protocol.events())
            assert isinstance(event_a, wsproto.events.TextMessage)
            assert event_a.data == "Hello World!"

            try:
                event_b = next(protocol.events())
            except StopIteration:
                protocol.receive_data(resp.extension.next_payload())
                event_b = next(protocol.events())

            assert isinstance(event_b, wsproto.events.BytesMessage)
            assert event_b.data == b"Foo Bar Baz!"

            resp.extension.send_payload(
                protocol.send(wsproto.events.CloseConnection(1000))
            )

            # gracefully close the sub protocol.
            resp.extension.close()

    @pytest.mark.skipif(
        WebSocketExtension is None, reason="test requires a WebSocket backend"
    )
    @pytest.mark.parametrize(
        "target_protocol",
        [
            "https",
            "http",
        ],
    )
    def test_basic_websocket_using_extension_kwargs(self, target_protocol: str) -> None:
        """
        This scenario verify the fundamentals around WebSocket as most
        users will do.
        """
        target_url = self.https_url if target_protocol == "https" else self.http_url

        with PoolManager(resolver=self.test_resolver, ca_certs=self.ca_authority) as pm:
            resp = pm.urlopen(
                "GET",
                target_url + "/websocket/echo",
                extension=WebSocketExtension(),
            )

            # The response ends with a "101 Switching Protocol"!
            assert resp.status == 101

            # The HTTP extension should be automatically loaded!
            assert resp.extension is not None

            # This response should not have a body, therefore don't try to read from
            # socket in there!
            assert resp.data == b""
            assert resp.read() == b""

            # The extension should use the available WebSocket backend.
            assert isinstance(resp.extension, WebSocketExtension)

            # send two example payloads, one of type string, one of type bytes.
            resp.extension.send_payload("Hello World!")
            resp.extension.send_payload(b"Foo Bar Baz!")

            # send a PING frame manually
            resp.extension.ping()

            # they should be echoed in order.
            assert resp.extension.next_payload() == "Hello World!"

            # send another PING frame manually
            resp.extension.ping()

            assert resp.extension.next_payload() == b"Foo Bar Baz!"

            # gracefully close the sub protocol.
            resp.extension.close()

    @pytest.mark.skipif(
        WebSocketExtension is None, reason="test requires a WebSocket backend"
    )
    @pytest.mark.parametrize(
        "target_protocol",
        [
            "wss",
            "ws",
        ],
    )
    def test_exception_leak_read_timeout(self, target_protocol: str) -> None:
        """Here we test both wss and ws because the low-level exception differ, we must
        check that both lead to our unified ReadTimeoutError."""
        target_url = self.https_url if target_protocol == "wss" else self.http_url
        target_url = (
            target_url.replace("https://", "wss://")
            if target_protocol == "wss"
            else target_url.replace("http://", "ws://")
        )

        with PoolManager(
            resolver=self.test_resolver,
            ca_certs=self.ca_authority,
            timeout=Timeout(read=1),
            retries=False,
        ) as pm:
            resp = pm.urlopen("GET", target_url + "/websocket/echo")

            # The response ends with a "101 Switching Protocol"!
            assert resp.status == 101

            # The HTTP extension should be automatically loaded!
            assert resp.extension is not None

            # This response should not have a body, therefore don't try to read from
            # socket in there!
            assert resp.data == b""
            assert resp.read() == b""

            # The extension should use the available WebSocket backend.
            assert isinstance(resp.extension, WebSocketExtension)

            with pytest.raises(ReadTimeoutError):
                resp.extension.next_payload()

            resp.extension.close()

    @pytest.mark.parametrize(
        "target_protocol, target_http",
        [
            ("sse", 11),
            ("sse", 20),
            ("sse", 30),
            ("psse", 11),
            ("psse", 20),
        ],
    )
    def test_server_side_event(self, target_protocol: str, target_http: int) -> None:
        target_url = self.https_url if target_protocol == "sse" else self.http_url
        target_url = (
            target_url.replace("https://", "sse://")
            if target_protocol == "sse"
            else target_url.replace("http://", "psse://")
        )

        disabled_svn = set()

        if target_http == 30 and _HAS_HTTP3_SUPPORT() is False:
            pytest.skip("Test requires http3 support")

        if target_http == 11:
            disabled_svn.add(HttpVersion.h2)
            disabled_svn.add(HttpVersion.h3)
        elif target_http == 20:
            disabled_svn.add(HttpVersion.h11)
            disabled_svn.add(HttpVersion.h3)
        elif target_http == 30:
            disabled_svn.add(HttpVersion.h11)
            disabled_svn.add(HttpVersion.h2)

        with PoolManager(
            resolver=self.test_resolver,
            ca_certs=self.ca_authority,
            disabled_svn=disabled_svn,
        ) as pm:
            resp = pm.urlopen("GET", target_url + "/sse?delay=1s&count=5")

            # The response ends with a "200 OK"!
            assert resp.status == 200

            # The HTTP extension should be automatically loaded!
            assert resp.extension is not None

            assert resp.version == target_http

            assert isinstance(resp.extension, ServerSideEventExtensionFromHTTP)

            events = []

            while resp.extension.closed is False:
                ev = resp.extension.next_payload()
                if ev is not None:
                    events.append(ev)

            assert len(events) == 5

            assert resp.extension.closed is True

            for event in events:
                assert event.json()  # type: ignore
                assert "timestamp" in event.json()  # type: ignore

            assert resp.trailers
            assert "server-timing" in resp.trailers

    @pytest.mark.parametrize(
        "target_protocol, target_http",
        [
            ("sse", 11),
            ("sse", 20),
            ("sse", 30),
            ("psse", 11),
            ("psse", 20),
        ],
    )
    def test_server_side_event_abort(
        self, target_protocol: str, target_http: int
    ) -> None:
        target_url = self.https_url if target_protocol == "sse" else self.http_url
        target_url = (
            target_url.replace("https://", "sse://")
            if target_protocol == "sse"
            else target_url.replace("http://", "psse://")
        )

        if target_http == 30 and _HAS_HTTP3_SUPPORT() is False:
            pytest.skip("Test requires http3 support")

        disabled_svn = set()

        if target_http == 11:
            disabled_svn.add(HttpVersion.h2)
            disabled_svn.add(HttpVersion.h3)
        elif target_http == 20:
            disabled_svn.add(HttpVersion.h11)
            disabled_svn.add(HttpVersion.h3)
        elif target_http == 30:
            disabled_svn.add(HttpVersion.h11)
            disabled_svn.add(HttpVersion.h2)

        with PoolManager(
            resolver=self.test_resolver,
            ca_certs=self.ca_authority,
            disabled_svn=disabled_svn,
        ) as pm:
            resp = pm.urlopen("GET", target_url + "/sse?delay=1s&count=5")

            # The response ends with a "200 OK"!
            assert resp.status == 200

            # The HTTP extension should be automatically loaded!
            assert resp.extension is not None

            assert isinstance(resp.extension, ServerSideEventExtensionFromHTTP)

            events = []

            while resp.extension.closed is False:
                events.append(resp.extension.next_payload())

                if len(events) == 2:
                    resp.extension.close()

            assert len(events) == 2

            assert resp.extension.closed is True

            for event in events:
                assert event.json()  # type: ignore
                assert "timestamp" in event.json()  # type: ignore

            assert not resp.trailers

    @pytest.mark.parametrize(
        "target_protocol, target_http",
        [
            ("sse", 20),
            ("sse", 30),
            ("psse", 20),
        ],
    )
    def test_server_side_event_multiplexed(
        self, target_protocol: str, target_http: int
    ) -> None:
        target_url = self.https_url if target_protocol == "sse" else self.http_url
        target_url = (
            target_url.replace("https://", "sse://")
            if target_protocol == "sse"
            else target_url.replace("http://", "psse://")
        )

        disabled_svn = set()

        if target_http == 30 and _HAS_HTTP3_SUPPORT() is False:
            pytest.skip("Test requires http3 support")

        if target_http == 20:
            disabled_svn.add(HttpVersion.h11)
            disabled_svn.add(HttpVersion.h3)
        elif target_http == 30:
            disabled_svn.add(HttpVersion.h11)
            disabled_svn.add(HttpVersion.h2)

        with PoolManager(
            resolver=self.test_resolver,
            ca_certs=self.ca_authority,
            disabled_svn=disabled_svn,
        ) as pm:
            before = time.perf_counter()

            promises = []

            promises.append(
                pm.urlopen(
                    "GET", target_url + "/sse?delay=1s&count=5", multiplexed=True
                )
            )
            promises.append(
                pm.urlopen(
                    "GET", target_url + "/sse?delay=1s&count=5", multiplexed=True
                )
            )
            promises.append(
                pm.urlopen(
                    "GET", target_url + "/sse?delay=1s&count=5", multiplexed=True
                )
            )

            responses = []

            responses.append(pm.get_response())
            responses.append(pm.get_response())
            responses.append(pm.get_response())

            assert pm.pools.rsize() == 1

            for resp in responses:
                assert resp is not None

                # The response ends with a "200 OK"!
                assert resp.status == 200

                # The HTTP extension should be automatically loaded!
                assert resp.extension is not None

                assert resp.version == target_http

                assert isinstance(resp.extension, ServerSideEventExtensionFromHTTP)

            events = []

            while any(e.extension.closed is False for e in responses):  # type: ignore
                for resp in responses:
                    assert resp is not None
                    if resp.extension.closed:  # type: ignore
                        continue
                    ev = resp.extension.next_payload()  # type: ignore
                    if ev is not None:
                        events.append(ev)

            assert len(events) == 5 * 3

            for event in events:
                assert event.json()  # type: ignore
                assert "timestamp" in event.json()  # type: ignore

            assert time.perf_counter() - before <= 10.0 + TIMEOUT_TOLERANCE

    @pytest.mark.skipif(
        WebSocketExtensionFromMultiplexedHTTP is None,
        reason="RFC 8441 requires wsproto",
    )
    @notWindows()
    def test_websocket_rfc8441(self) -> None:
        target_url = self.https_haproxy_url
        target_url = target_url.replace("https://", "wss+rfc8441://")

        with PoolManager(resolver=self.test_resolver, ca_certs=self.ca_authority) as pm:
            resp = pm.urlopen("GET", target_url + "/websocket/echo", timeout=2)

            # The response SHOULD NOT end with a "101 Switching Protocol"!
            # We don't switch protocol, we only get authorized to R/W in the
            # given stream. HTTP/2 remain there.
            assert resp.status == 200

            # The HTTP extension should be automatically loaded!
            assert resp.extension is not None

            # This response should not have a body, therefore don't try to read from
            # socket in there!
            assert resp.data == b""
            assert resp.read() == b""

            # the extension here should be WebSocketExtensionFromMultiplexedHTTP
            assert isinstance(resp.extension, WebSocketExtensionFromMultiplexedHTTP)

            # send two example payloads, one of type string, one of type bytes.
            resp.extension.send_payload("Hello World!")
            resp.extension.send_payload(b"Foo Bar Baz!")

            # they should be echoed in order.
            assert resp.extension.next_payload() == "Hello World!"
            assert resp.extension.next_payload() == b"Foo Bar Baz!"

            # gracefully close the sub protocol.
            resp.extension.close()

    @pytest.mark.skipif(
        WebSocketExtensionFromMultiplexedHTTP is None,
        reason="RFC 8441 requires wsproto",
    )
    @notWindows()
    @pytest.mark.parametrize("text", [False, True], ids=["binary", "text"])
    def test_websocket_rfc8441_flow_control_and_reuse(self, text: bool) -> None:
        target_url = self.https_haproxy_url.replace("https://", "wss+rfc8441://")
        random = Random(0)
        # Distinct payloads keep compression from collapsing the transfer.
        data = [
            bytes(random.getrandbits(8) for _ in range(6 * 1024)) for _ in range(32)
        ]
        payloads = [payload.hex() for payload in data] if text else data

        with PoolManager(
            resolver=self.test_resolver,
            ca_certs=self.ca_authority,
            disabled_svn={HttpVersion.h11, HttpVersion.h3},
            maxsize=1,
            block=True,
            timeout=5,
            retries=False,
        ) as pm:
            pool = pm.connection_from_url(self.https_haproxy_url)
            assert pm.connection_from_url(target_url) is pool
            resp = pm.urlopen("GET", target_url + "/websocket/echo", pool_timeout=5)
            assert resp.status == 200 and resp.version == 20
            ws = resp.extension
            assert isinstance(ws, WebSocketExtensionFromMultiplexedHTTP)
            try:
                # Send beyond the initial HTTP/2 window before consuming echoes.
                for payload in payloads:
                    ws.send_payload(payload)

                # Read another stream while the WebSocket echoes are pending.
                other = pm.urlopen(
                    "GET", self.https_haproxy_url + "/get", pool_timeout=5
                )
                assert other.status == 200 and other.version == 20
                assert other.json()["url"].endswith("/get")
                assert pool.num_connections == 1
                assert not ws.closed

                for payload in payloads:
                    assert ws.next_payload() == payload
                ws.send_payload("after the batch")
                assert ws.next_payload() == "after the batch"
            finally:
                ws.close()

            assert ws.closed
            other = pm.urlopen("GET", self.https_haproxy_url + "/get", pool_timeout=5)
            assert other.status == 200 and other.version == 20
            assert other.json()["url"].endswith("/get")
            assert pool.num_connections == 1
