from __future__ import annotations

import asyncio
import time
from random import Random

import pytest

from urllib3 import AsyncPoolManager, HttpVersion, Timeout
from urllib3.backend.hface import _HAS_HTTP3_SUPPORT
from urllib3.contrib.webextensions._async import (
    AsyncFastWebSocketExtensionFromHTTP,
    AsyncRawExtensionFromHTTP,
    AsyncServerSideEventExtensionFromHTTP,
    AsyncWebSocketExtensionFromHTTP,
    AsyncWebSocketExtensionFromMultiplexedHTTP,
)
from urllib3.exceptions import ReadTimeoutError, URLSchemeUnknown

from ... import TIMEOUT_TOLERANCE, notWindows
from .. import TraefikTestCase


AsyncWebSocketExtension = (
    AsyncWebSocketExtensionFromHTTP
    if AsyncWebSocketExtensionFromHTTP is not None
    else AsyncFastWebSocketExtensionFromHTTP
)


@pytest.mark.asyncio
class TestWebExtensions(TraefikTestCase):
    @notWindows()  # The Windows stack does not provide the HAProxy RFC 8441 endpoint.
    @pytest.mark.skipif(
        AsyncWebSocketExtensionFromMultiplexedHTTP is None,
        reason="test requires wsproto",
    )
    @pytest.mark.parametrize("use_scheme", [False, True])
    async def test_http2_only_extension_with_deferred_response(
        self, use_scheme: bool
    ) -> None:
        from urllib3 import ResponsePromise

        class HTTP2WebSocket(AsyncWebSocketExtensionFromMultiplexedHTTP):
            @staticmethod
            def implementation() -> str:
                return "test-h2-only"

            @staticmethod
            def supported_svn() -> set[HttpVersion]:
                return {HttpVersion.h2}

        async with AsyncPoolManager(
            resolver=self.test_async_resolver,
            ca_certs=self.ca_authority,
            disabled_svn={HttpVersion.h3},
            timeout=5,
            retries=False,
        ) as manager:
            target_url = self.https_haproxy_url
            if use_scheme:
                target_url = target_url.replace("https://", "wss+test-h2-only://")
            promise = await manager.urlopen(
                "GET",
                target_url + "/websocket/echo",
                extension=None if use_scheme else HTTP2WebSocket(),
                multiplexed=True,
            )
            assert isinstance(promise, ResponsePromise)
            response = await manager.get_response(promise=promise)
            assert response is not None
            assert response.status == 200 and response.version == 20
            assert response.extension is not None
            assert response.extension.supported_svn() == {HttpVersion.h2}
            await response.extension.send_payload("HTTP/2 extension")
            assert await response.extension.next_payload() == "HTTP/2 extension"
            await response.extension.close()
            normal = await manager.urlopen("GET", self.https_haproxy_url + "/get")
            assert normal.status == 200 and normal.version == 20
            assert manager.connection_pool_kw["disabled_svn"] == {HttpVersion.h3}

    async def test_unknown_implementation(self) -> None:
        target_url = self.https_url
        target_url = target_url.replace("https://", "wss+wzproto://")

        async with AsyncPoolManager(
            resolver=self.test_async_resolver, ca_certs=self.ca_authority
        ) as pm:
            with pytest.raises(URLSchemeUnknown):
                await pm.urlopen("GET", target_url + "/websocket/echo")

    @pytest.mark.skipif(
        AsyncWebSocketExtension is None, reason="test requires a WebSocket backend"
    )
    @pytest.mark.parametrize(
        "target_protocol",
        [
            "wss",
            "ws",
        ],
    )
    async def test_basic_websocket_automated(self, target_protocol: str) -> None:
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

        async with AsyncPoolManager(
            resolver=self.test_async_resolver, ca_certs=self.ca_authority
        ) as pm:
            resp = await pm.urlopen("GET", target_url + "/websocket/echo")

            # The response ends with a "101 Switching Protocol"!
            assert resp.status == 101

            # The HTTP extension should be automatically loaded!
            assert resp.extension is not None

            # This response should not have a body, therefore don't try to read from
            # socket in there!
            assert (await resp.data) == b""
            assert (await resp.read()) == b""

            # The extension should use the available WebSocket backend.
            assert isinstance(resp.extension, AsyncWebSocketExtension)

            # send two example payloads, one of type string, one of type bytes.
            await resp.extension.send_payload("Hello World!")
            await resp.extension.send_payload(b"Foo Bar Baz!")

            # send a PING frame manually
            await resp.extension.ping()

            # they should be echoed in order.
            assert (await resp.extension.next_payload()) == "Hello World!"

            # send another PING frame manually
            await resp.extension.ping()

            assert (await resp.extension.next_payload()) == b"Foo Bar Baz!"

            # gracefully close the sub protocol.
            await resp.extension.close()

    @pytest.mark.skipif(
        AsyncWebSocketExtensionFromHTTP is None, reason="test requires wsproto"
    )
    @pytest.mark.parametrize(
        "target_protocol",
        [
            "https",
            "http",
        ],
    )
    async def test_basic_websocket_manual(self, target_protocol: str) -> None:
        """
        Users shall be capable of negotiating WebSocket manually. Therefore
        urllib3-future wouldn't know it's about WebSocket and would return an
        agnostic HTTP extension (direct stream access I/O). Leaving the
        protocol part to the user capable hands!
        """
        target_url = self.https_url if target_protocol == "https" else self.http_url
        import wsproto

        async with AsyncPoolManager(
            disabled_svn={HttpVersion.h2, HttpVersion.h3},
            resolver=self.test_async_resolver,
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

            resp = await pm.urlopen(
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
            assert (await resp.data) == b""
            assert (await resp.read()) == b""

            # the extension here should be RawExtensionFromHTTP
            assert isinstance(resp.extension, AsyncRawExtensionFromHTTP)

            fake_http_response = b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"

            fake_http_response += b"Sec-Websocket-Accept: "

            accept_token: str | None = resp.headers.get("Sec-Websocket-Accept")

            assert accept_token is not None

            fake_http_response += accept_token.encode() + b"\r\n\r\n"

            protocol.receive_data(fake_http_response)

            next(protocol.events())  # just remove the "Accept" event from queue!

            # send two example payloads, one of type string, one of type bytes.
            await resp.extension.send_payload(
                protocol.send(wsproto.events.TextMessage("Hello World!"))
            )
            await resp.extension.send_payload(
                protocol.send(wsproto.events.BytesMessage(b"Foo Bar Baz!"))
            )

            protocol.receive_data(await resp.extension.next_payload())

            # they should be echoed in order.
            event_a = next(protocol.events())
            assert isinstance(event_a, wsproto.events.TextMessage)
            assert event_a.data == "Hello World!"

            try:
                event_b = next(protocol.events())
            except StopIteration:
                protocol.receive_data(await resp.extension.next_payload())
                event_b = next(protocol.events())

            assert isinstance(event_b, wsproto.events.BytesMessage)
            assert event_b.data == b"Foo Bar Baz!"

            await resp.extension.send_payload(
                protocol.send(wsproto.events.CloseConnection(1000))
            )

            # gracefully close the sub protocol.
            await resp.extension.close()

    @pytest.mark.skipif(
        AsyncWebSocketExtension is None, reason="test requires a WebSocket backend"
    )
    @pytest.mark.parametrize(
        "target_protocol",
        [
            "https",
            "http",
        ],
    )
    async def test_basic_websocket_using_extension_kwargs(
        self, target_protocol: str
    ) -> None:
        """
        This scenario verify the fundamentals around WebSocket as most
        users will do.
        """
        target_url = self.https_url if target_protocol == "https" else self.http_url

        async with AsyncPoolManager(
            resolver=self.test_async_resolver, ca_certs=self.ca_authority
        ) as pm:
            resp = await pm.urlopen(
                "GET",
                target_url + "/websocket/echo",
                extension=AsyncWebSocketExtension(),
            )

            # The response ends with a "101 Switching Protocol"!
            assert resp.status == 101

            # The HTTP extension should be automatically loaded!
            assert resp.extension is not None

            # This response should not have a body, therefore don't try to read from
            # socket in there!
            assert (await resp.data) == b""
            assert (await resp.read()) == b""

            # The extension should use the available WebSocket backend.
            assert isinstance(resp.extension, AsyncWebSocketExtension)

            # send two example payloads, one of type string, one of type bytes.
            await resp.extension.send_payload("Hello World!")
            await resp.extension.send_payload(b"Foo Bar Baz!")

            # they should be echoed in order.
            assert (await resp.extension.next_payload()) == "Hello World!"
            assert (await resp.extension.next_payload()) == b"Foo Bar Baz!"

            # gracefully close the sub protocol.
            await resp.extension.close()

    @pytest.mark.skipif(
        AsyncWebSocketExtension is None, reason="test requires a WebSocket backend"
    )
    @pytest.mark.parametrize(
        "target_protocol",
        [
            "wss",
            "ws",
        ],
    )
    async def test_exception_leak_read_timeout(self, target_protocol: str) -> None:
        """Here we test both wss and ws because the low-level exception differ, we must
        check that both lead to our unified ReadTimeoutError."""
        target_url = self.https_url if target_protocol == "wss" else self.http_url
        target_url = (
            target_url.replace("https://", "wss://")
            if target_protocol == "wss"
            else target_url.replace("http://", "ws://")
        )

        async with AsyncPoolManager(
            resolver=self.test_async_resolver,
            ca_certs=self.ca_authority,
            timeout=Timeout(read=1),
            retries=False,
        ) as pm:
            resp = await pm.urlopen("GET", target_url + "/websocket/echo")

            # The response ends with a "101 Switching Protocol"!
            assert resp.status == 101

            # The HTTP extension should be automatically loaded!
            assert resp.extension is not None

            # This response should not have a body, therefore don't try to read from
            # socket in there!
            assert (await resp.data) == b""
            assert (await resp.read()) == b""

            # The extension should use the available WebSocket backend.
            assert isinstance(resp.extension, AsyncWebSocketExtension)

            with pytest.raises(ReadTimeoutError):
                await resp.extension.next_payload()

            await resp.extension.close()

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
    async def test_server_side_event(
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

        async with AsyncPoolManager(
            resolver=self.test_async_resolver,
            ca_certs=self.ca_authority,
            disabled_svn=disabled_svn,
        ) as pm:
            resp = await pm.urlopen("GET", target_url + "/sse?delay=1s&count=5")

            # The response ends with a "200 OK"!
            assert resp.status == 200

            # The HTTP extension should be automatically loaded!
            assert resp.extension is not None

            assert resp.version == target_http

            assert isinstance(resp.extension, AsyncServerSideEventExtensionFromHTTP)

            events = []

            while resp.extension.closed is False:
                ev = await resp.extension.next_payload()
                print(ev)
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
    async def test_server_side_event_abort(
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

        async with AsyncPoolManager(
            resolver=self.test_async_resolver,
            ca_certs=self.ca_authority,
            disabled_svn=disabled_svn,
        ) as pm:
            resp = await pm.urlopen("GET", target_url + "/sse?delay=1s&count=5")

            # The response ends with a "200 OK"!
            assert resp.status == 200

            # The HTTP extension should be automatically loaded!
            assert resp.extension is not None

            assert isinstance(resp.extension, AsyncServerSideEventExtensionFromHTTP)

            events = []

            while resp.extension.closed is False:
                events.append(await resp.extension.next_payload())

                if len(events) == 2:
                    await resp.extension.close()

            assert len(events) == 2

            assert resp.extension.closed is True

            for event in events:
                assert event.json()  # type: ignore
                assert "timestamp" in event.json()  # type: ignore

            assert not resp.trailers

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
    async def test_server_side_event_abort_during_read(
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

        async with AsyncPoolManager(
            resolver=self.test_async_resolver,
            ca_certs=self.ca_authority,
            disabled_svn=disabled_svn,
        ) as pm:
            resp = await pm.urlopen("GET", target_url + "/sse?delay=1s&count=5")

            # The response ends with a "200 OK"!
            assert resp.status == 200

            # The HTTP extension should be automatically loaded!
            assert resp.extension is not None

            assert isinstance(resp.extension, AsyncServerSideEventExtensionFromHTTP)

            async def cancel() -> None:
                await asyncio.sleep(2)
                if resp.extension:
                    await resp.extension.close()

            cancel_task = asyncio.create_task(cancel())

            events = []

            while resp.extension.closed is False:
                event = await resp.extension.next_payload()
                if event:
                    events.append(event)

            # A background close failure must not be mistaken for successful EOF.
            await cancel_task

            # add toleration for very slow environments
            # should be 2 events, but we saw flaky 3 due
            # to external factors. not our fault.
            assert 1 < len(events) <= 3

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
    async def test_server_side_event_multiplexed(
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

        async with AsyncPoolManager(
            resolver=self.test_async_resolver,
            ca_certs=self.ca_authority,
            disabled_svn=disabled_svn,
        ) as pm:
            before = time.perf_counter()

            await asyncio.gather(
                *[
                    pm.urlopen(
                        "GET", target_url + "/sse?delay=1s&count=5", multiplexed=True
                    ),
                    pm.urlopen(
                        "GET", target_url + "/sse?delay=1s&count=5", multiplexed=True
                    ),
                    pm.urlopen(
                        "GET", target_url + "/sse?delay=1s&count=5", multiplexed=True
                    ),
                ]
            )

            responses = await asyncio.gather(
                *[pm.get_response(), pm.get_response(), pm.get_response()]
            )

            assert pm.pools.rsize() == 1

            for resp in responses:
                assert resp is not None
                # The response ends with a "200 OK"!
                assert resp.status == 200

                # The HTTP extension should be automatically loaded!
                assert resp.extension is not None

                assert resp.version == target_http

                assert isinstance(resp.extension, AsyncServerSideEventExtensionFromHTTP)

            events = []

            while any(e.extension.closed is False for e in responses):  # type: ignore
                for resp in responses:
                    assert resp is not None
                    if resp.extension.closed:  # type: ignore
                        continue
                    ev = await resp.extension.next_payload()  # type: ignore
                    if ev is not None:
                        events.append(ev)

            assert len(events) == 5 * 3

            for event in events:
                assert event.json()  # type: ignore
                assert "timestamp" in event.json()  # type: ignore

            assert time.perf_counter() - before <= 10.0 + TIMEOUT_TOLERANCE

    @pytest.mark.skipif(
        AsyncWebSocketExtensionFromMultiplexedHTTP is None,
        reason="RFC 8441 requires wsproto",
    )
    @notWindows()
    async def test_websocket_rfc8441(self) -> None:
        target_url = self.https_haproxy_url
        target_url = target_url.replace("https://", "wss+rfc8441://")

        async with AsyncPoolManager(
            resolver=self.test_async_resolver, ca_certs=self.ca_authority
        ) as pm:
            resp = await pm.urlopen("GET", target_url + "/websocket/echo", timeout=2)

            # The response SHOULD NOT end with a "101 Switching Protocol"!
            # We don't switch protocol, we only get authorized to R/W in the
            # given stream. HTTP/2 remain there.
            assert resp.status == 200

            # The HTTP extension should be automatically loaded!
            assert resp.extension is not None

            # This response should not have a body, therefore don't try to read from
            # socket in there!
            assert (await resp.data) == b""
            assert (await resp.read()) == b""

            # the extension here should be WebSocketExtensionFromMultiplexedHTTP
            assert isinstance(
                resp.extension, AsyncWebSocketExtensionFromMultiplexedHTTP
            )

            # send two example payloads, one of type string, one of type bytes.
            await resp.extension.send_payload("Hello World!")
            await resp.extension.send_payload(b"Foo Bar Baz!")

            # they should be echoed in order.
            assert (await resp.extension.next_payload()) == "Hello World!"
            assert (await resp.extension.next_payload()) == b"Foo Bar Baz!"

            # gracefully close the sub protocol.
            await resp.extension.close()

    @pytest.mark.skipif(
        AsyncWebSocketExtensionFromMultiplexedHTTP is None,
        reason="RFC 8441 requires wsproto",
    )
    @notWindows()
    @pytest.mark.parametrize("text", [False, True], ids=["binary", "text"])
    async def test_websocket_rfc8441_flow_control_and_reuse(self, text: bool) -> None:
        target_url = self.https_haproxy_url.replace("https://", "wss+rfc8441://")
        random = Random(0)
        # Distinct payloads keep compression from collapsing the transfer.
        data = [
            bytes(random.getrandbits(8) for _ in range(6 * 1024)) for _ in range(32)
        ]
        payloads = [payload.hex() for payload in data] if text else data

        async with AsyncPoolManager(
            resolver=self.test_async_resolver,
            ca_certs=self.ca_authority,
            disabled_svn={HttpVersion.h11, HttpVersion.h3},
            maxsize=1,
            block=True,
            timeout=5,
            retries=False,
        ) as pm:
            pool = await pm.connection_from_url(self.https_haproxy_url)
            assert await pm.connection_from_url(target_url) is pool
            resp = await pm.urlopen(
                "GET", target_url + "/websocket/echo", pool_timeout=5
            )
            assert resp.status == 200 and resp.version == 20
            ws = resp.extension
            assert isinstance(ws, AsyncWebSocketExtensionFromMultiplexedHTTP)
            try:
                # Send beyond the initial HTTP/2 window before consuming echoes.
                for payload in payloads:
                    await ws.send_payload(payload)

                # Read another stream while the WebSocket echoes are pending.
                other = await pm.urlopen(
                    "GET", self.https_haproxy_url + "/get", pool_timeout=5
                )
                assert other.status == 200 and other.version == 20
                assert (await other.json())["url"].endswith("/get")
                assert pool.num_connections == 1
                assert not ws.closed

                for payload in payloads:
                    assert await ws.next_payload() == payload
                await ws.send_payload("after the batch")
                assert await ws.next_payload() == "after the batch"
            finally:
                await ws.close()

            assert ws.closed
            other = await pm.urlopen(
                "GET", self.https_haproxy_url + "/get", pool_timeout=5
            )
            assert other.status == 200 and other.version == 20
            assert (await other.json())["url"].endswith("/get")
            assert pool.num_connections == 1
