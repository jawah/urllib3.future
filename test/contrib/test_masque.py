from __future__ import annotations

import asyncio
import socket
import ssl
import sys
import threading
import typing
from contextlib import contextmanager
from pathlib import Path
from time import monotonic
from unittest.mock import Mock

import pytest
import trustme
from jh2.config import H2Configuration  # type: ignore[import-untyped]
from jh2.connection import H2Connection  # type: ignore[import-untyped]
from jh2.events import RequestReceived  # type: ignore[import-untyped]

import urllib3
from dummyserver.server import run_loop_in_thread
from urllib3 import HttpVersion
from urllib3._typing import ProxyConfig
from urllib3.backend.hface import _HAS_HTTP3_SUPPORT
from urllib3.exceptions import (
    ProxyError,
    ProxySchemeUnknown,
    ProxySchemeUnsupported,
    SSLError,
)

if not _HAS_HTTP3_SUPPORT():
    pytest.skip("HTTP/3 unavailable", allow_module_level=True)

import qh3
from qh3 import H3Connection, QuicConfiguration, h3_events
from qh3.asyncio.protocol import QuicConnectionProtocol
from qh3.asyncio.server import QuicServer
from qh3.h3.connection import Setting

if not hasattr(qh3.QuicConnection, "get_send_buffer_size"):
    pytest.skip("qh3 lacks stream backpressure", allow_module_level=True)

from urllib3.contrib.hface._configuration import QuicTLSConfig
from urllib3.contrib.hface.protocols.http3 import HTTP3ProtocolAioQuicImpl
from urllib3.contrib.masque import _protocol
from urllib3.contrib.masque._async import AsyncTransport
from urllib3.contrib.masque._protocol import Capsules, Tunnel, _datagram, _headers
from urllib3.contrib.masque._transport import SyncTransport, Transport
from urllib3.util.ssltransport import SSLTransport
from urllib3.util.url import parse_url


@contextmanager
def _relay_loop() -> typing.Iterator[asyncio.AbstractEventLoop]:
    if sys.platform != "win32":
        with run_loop_in_thread() as io_loop:
            yield typing.cast(typing.Any, io_loop).asyncio_loop
        return

    # Sending to an expired client's UDP port can stop the Windows proactor
    # from receiving further datagrams (CPython gh-127057).
    loop = asyncio.SelectorEventLoop()
    thread = threading.Thread(target=loop.run_forever)
    thread.start()
    try:
        yield loop
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join()
        loop.close()


@pytest.fixture
def relay(
    tmp_path: Path, request: pytest.FixtureRequest
) -> typing.Iterator[tuple[str, str, list[dict[bytes, bytes]]]]:
    """Local proxy and origins. Only the proxy knows where origin.invalid lives."""
    use_capsules = getattr(request, "param", False)
    ca = trustme.CA()
    cafile = tmp_path / "ca.pem"
    ca.cert_pem.write_to_path(cafile)
    cert = ca.issue_cert(
        "127.0.0.1", "origin.invalid", "another.invalid", "proxy.invalid"
    )
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    cert.configure_cert(tls)
    tls.set_alpn_protocols(["h2", "http/1.1"])
    seen: list[dict[bytes, bytes]] = []
    errors: list[Exception] = []

    class HTTP(H3Connection):
        def _get_local_settings(self) -> dict[int, int]:
            return {
                **super()._get_local_settings(),
                Setting.ENABLE_CONNECT_PROTOCOL: 1,
                Setting.H3_DATAGRAM: int(not use_capsules),
            }

    class Peer(QuicConnectionProtocol):
        def __init__(self, *args: typing.Any, **kwargs: typing.Any) -> None:
            super().__init__(*args, **kwargs)
            self.http = HTTP(self._quic)
            self.incoming = ssl.MemoryBIO()
            self.outgoing = ssl.MemoryBIO()
            self.tls = tls.wrap_bio(self.incoming, self.outgoing, server_side=True)
            self.data = b""
            self.h2 = H2Connection(H2Configuration(client_side=False))
            self.h2.initiate_connection()
            self.secure = False
            self.datagrams = False
            self.capsules = Capsules()

        def quic_event_received(self, event: typing.Any) -> None:
            try:
                for frame in self.http.handle_event(event):
                    self.handle(frame)
            except Exception as exc:
                errors.append(exc)
                self.close()

        def handle(self, frame: h3_events.H3Event) -> None:
            if isinstance(frame, h3_events.HeadersReceived):
                fields = dict(frame.headers)
                seen.append(fields)
                # The same listener handles the outer CONNECT and the inner GET.
                tls_bridge = self._quic._tls
                assert tls_bridge is not None
                params = tls_bridge.remote_transport_parameters
                assert params is not None
                if fields[b":method"] == b"GET":
                    assert params.max_udp_payload_size == 1200
                    self.http.send_headers(frame.stream_id, [(b":status", b"200")])
                    self.http.send_data(frame.stream_id, b"ok", end_stream=True)
                    return
                assert params.max_udp_payload_size == 1472
                if fields.get(b"proxy-authorization") != b"Bearer test":
                    self.http.send_headers(
                        frame.stream_id, [(b":status", b"407")], end_stream=True
                    )
                    return
                if fields[b":authority"] == b"192.0.2.1:80":
                    self.http.send_headers(
                        frame.stream_id, [(b":status", b"502")], end_stream=True
                    )
                    return
                if fields[b":authority"] == b"192.0.2.2:80":
                    return  # The proxy never answers this CONNECT.
                self.datagrams = b":protocol" in fields
                if self.datagrams and b"tcp-only" in fields:
                    self.http.send_headers(
                        frame.stream_id, [(b":status", b"501")], end_stream=True
                    )
                    return
                self.check_host = fields[b":authority"].startswith(b"[2001:db8::1]")
                self.secure = fields[b":authority"].endswith(b":443")
                self.http.send_headers(
                    frame.stream_id,
                    [(b":status", b"200"), (b"capsule-protocol", b"?1")],
                )
            elif isinstance(frame, h3_events.DatagramReceived):
                assert frame.flow_id == 0 and frame.data[0] == 0
                assert len(frame.data) <= 1201
                bridge.peer = self
                udp.sendto(frame.data[1:])
            elif isinstance(frame, h3_events.DataReceived):
                if self.datagrams:
                    bridge.peer = self
                    for packet in self.capsules.feed(frame.data):
                        udp.sendto(packet)
                    return
                if self.secure:
                    self.incoming.write(frame.data)
                    try:
                        self.tls.do_handshake()
                        self.data += self.tls.read()
                    except ssl.SSLWantReadError:
                        pass
                    if self.data and self.tls.selected_alpn_protocol() == "h2":
                        for event in self.h2.receive_data(self.data):
                            if isinstance(event, RequestReceived):
                                assert b"proxy-authorization" not in dict(event.headers)
                                if self.check_host:
                                    assert (
                                        dict(event.headers)[b":authority"].rstrip(b".")
                                        == b"origin.invalid"
                                    )
                                self.h2.send_headers(
                                    event.stream_id, [(b":status", b"200")]
                                )
                                self.h2.send_data(
                                    event.stream_id, b"ok", end_stream=True
                                )
                        self.data = b""
                        response = self.h2.data_to_send()
                        if response:
                            self.tls.write(response)
                    if self.outgoing.pending:
                        self.http.send_data(
                            frame.stream_id, self.outgoing.read(), end_stream=False
                        )
                else:
                    self.data += frame.data
                if b"\r\n\r\n" in self.data:
                    assert self.data.startswith(b"GET / HTTP/1.1")
                    assert b"proxy-authorization" not in self.data.lower()
                    if self.check_host:
                        assert b"host: origin.invalid" in self.data.lower()
                    response = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"
                    if self.secure:
                        self.tls.write(response)
                        response = self.outgoing.read()
                    self.http.send_data(frame.stream_id, response, end_stream=False)
                    self.data = b""

    class Bridge(asyncio.DatagramProtocol):
        peer: Peer

        def datagram_received(self, data: bytes, addr: typing.Any) -> None:
            # A TLS alert can close the tunnel before the last datagram arrives.
            if self.peer._quic._close_event is not None:
                return
            if use_capsules:
                capsule = (
                    b"\x00" + (0x4001 + len(data)).to_bytes(2, "big") + b"\x00" + data
                )
                self.peer.http.send_data(0, capsule[:2], end_stream=False)
                self.peer.http.send_data(0, capsule[2:], end_stream=False)
            else:
                self.peer.http.send_datagram(0, b"\x00" + data)
            self.peer.transmit()

    bridge = Bridge()

    async def start() -> tuple[typing.Any, typing.Any]:
        cfg = QuicConfiguration(
            is_client=False,
            alpn_protocols=["h3"],
            max_datagram_frame_size=65536,
            max_datagram_size=1280,
        )
        cfg.load_cert_chain(
            cert.cert_chain_pems[0].bytes(), cert.private_key_pem.bytes()
        )
        loop = asyncio.get_running_loop()
        listener, server = await loop.create_datagram_endpoint(
            lambda: QuicServer(configuration=cfg, create_protocol=Peer),
            local_addr=("127.0.0.1", 0),
        )
        forward, _ = await loop.create_datagram_endpoint(
            lambda: bridge, remote_addr=listener.get_extra_info("sockname")
        )
        return server, forward

    with _relay_loop() as loop:
        server, udp = asyncio.run_coroutine_threadsafe(start(), loop).result(10)
        try:
            port = server._transport.get_extra_info("sockname")[1]
            yield f"masque://127.0.0.1:{port}", str(cafile), seen
        finally:

            async def stop() -> None:
                peers = set(server._protocols.values())
                for peer in peers:
                    peer.close()
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*(peer.wait_closed() for peer in peers)), 5
                    )
                finally:
                    server.close()
                    udp.close()

            asyncio.run_coroutine_threadsafe(stop(), loop).result(10)
            assert not errors


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("local_dns", [False, True])
@pytest.mark.parametrize(
    "version,relay",
    [
        (None, False),
        (HttpVersion.h11, False),
        (HttpVersion.h2, False),
        (HttpVersion.h3, False),
        (HttpVersion.h3, True),
    ],
    indirect=["relay"],
)
async def test_proxy(
    relay: tuple[str, str, list[dict[bytes, bytes]]],
    version: HttpVersion | None,
    asynchronous: bool,
    local_dns: bool,
) -> None:
    if version == HttpVersion.h3 and _protocol.tunnel_connection_class() is None:
        pytest.skip("qh3 lacks configurable receive MTU")
    url, ca, seen = relay
    target = ("https" if version else "http") + "://origin.invalid./"
    params: dict[str, typing.Any] = dict(
        proxy_headers={"Proxy-Authorization": "Bearer test"},
        proxy_ssl_context=ssl.create_default_context(cafile=ca),
        ca_certs=ca,
        timeout=3,
        retries=False,
        disabled_svn=set(HttpVersion) - {version or HttpVersion.h11},
        happy_eyeballs=True,
    )
    if local_dns:
        url = url.replace("masque://127.0.0.1", "masque+localdns://proxy.invalid")
        params["resolver"] = (
            "in-memory://default?hosts=proxy.invalid:127.0.0.1,origin.invalid.:2001:db8::1"
        )
    expected = {HttpVersion.h3: 30, HttpVersion.h2: 20, HttpVersion.h11: 11}[
        version or HttpVersion.h11
    ]
    if asynchronous:
        async with urllib3.async_proxy_from_url(url, **params) as apm:
            for _ in range(2):
                ar = await apm.request("GET", target)
                assert await ar.data == b"ok"
                assert ar.version == expected
    else:
        with urllib3.proxy_from_url(url, **params) as pm:
            for _ in range(2):
                r = pm.request("GET", target)
                assert r.data == b"ok"
                assert r.version == expected
    assert seen[0][b":method"] == b"CONNECT"
    if version == HttpVersion.h3:
        host = b"2001%3Adb8%3A%3A1" if local_dns else b"origin.invalid."
        assert seen[0][b":path"] == b"/.well-known/masque/udp/" + host + b"/443/"
        assert seen[1][b":authority"].rstrip(b".") == b"origin.invalid"
        assert seen[0][b":protocol"] == b"connect-udp"
        assert len(seen) == 3
        assert all(b"proxy-authorization" not in h for h in seen[1:])
    else:
        assert len(seen) == 1
        host = b"[2001:db8::1]" if local_dns else b"origin.invalid."
        assert seen[0][b":authority"] == host + (b":443" if version else b":80")
        assert b":path" not in seen[0] and b":scheme" not in seen[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("case", ["fallback", "no_address", "literal", "denied"])
async def test_local_dns(
    relay: tuple[str, str, list[dict[bytes, bytes]]], asynchronous: bool, case: str
) -> None:
    url, ca, seen = relay
    url = url.replace("masque://127.0.0.1", "masque+localdns://proxy.invalid")
    records = (
        "origin.invalid:192.0.2.1,origin.invalid:192.0.2.2,origin.invalid:192.0.2.3"
    )
    if case == "no_address":
        records = "origin.invalid:invalid.invalid"
    opts: dict[str, typing.Any] = dict(
        resolver="in-memory://default?hosts=proxy.invalid:127.0.0.1," + records,
        proxy_headers={}
        if case == "denied"
        else {"Proxy-Authorization": "Bearer test"},
        proxy_ssl_context=ssl.create_default_context(cafile=ca),
        retries=False,
        timeout=1,
    )
    target = "http://192.0.2.3/" if case == "literal" else "http://origin.invalid/"
    error = {"no_address": "No IP address", "denied": "407"}.get(case)
    if asynchronous:
        async with urllib3.AsyncProxyManager(url, **opts) as apm:
            if error:
                with pytest.raises(ProxyError, match=error):
                    await apm.request("GET", target)
            else:
                assert (await apm.request("GET", target)).status == 200
    else:
        with urllib3.ProxyManager(url, **opts) as pm:
            if error:
                with pytest.raises(ProxyError, match=error):
                    pm.request("GET", target)
            else:
                assert pm.request("GET", target).status == 200
    assert [h[b":authority"] for h in seen] == {
        "fallback": [b"192.0.2.1:80", b"192.0.2.2:80", b"192.0.2.3:80"],
        "no_address": [],
        "literal": [b"192.0.2.3:80"],
        "denied": [b"192.0.2.1:80"],
    }[case]


def test_local_dns_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = iter([0.0, 5.0])
    monkeypatch.setattr("urllib3.contrib.masque.monotonic", lambda: next(clock, 5.0))
    with urllib3.ProxyManager(
        "masque+localdns://proxy.invalid",
        resolver="in-memory://default?hosts=proxy.invalid:127.0.0.1,origin.invalid:192.0.2.1",
        timeout=1,
        retries=False,
    ) as pm:
        with pytest.raises(ProxyError, match="timed out"):
            pm.request("GET", "http://origin.invalid/")


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_rejected_proxy(
    relay: tuple[str, str, list[dict[bytes, bytes]]], asynchronous: bool
) -> None:
    url, ca, seen = relay
    ctx = ssl.create_default_context(cafile=ca)
    with pytest.raises(ProxyError, match="407"):
        if asynchronous:
            async with urllib3.AsyncProxyManager(
                url, proxy_ssl_context=ctx, retries=False, timeout=3
            ) as apm:
                await apm.request("GET", "https://origin.invalid/")
        else:
            with urllib3.ProxyManager(
                url, proxy_ssl_context=ctx, retries=False, timeout=3
            ) as pm:
                pm.request("GET", "https://origin.invalid/")
    assert len(seen) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_connect_udp_unsupported(
    relay: tuple[str, str, list[dict[bytes, bytes]]], asynchronous: bool
) -> None:
    if _protocol.tunnel_connection_class() is None:
        pytest.skip("qh3 lacks configurable receive MTU")
    proxy, ca, seen = relay
    disabled = {HttpVersion.h2}
    opts: dict[str, typing.Any] = dict(
        proxy_headers={"Proxy-Authorization": "Bearer test", "TCP-Only": "yes"},
        proxy_ssl_context=ssl.create_default_context(cafile=ca),
        ca_certs=ca,
        disabled_svn=disabled,
        preemptive_quic_cache={("origin.invalid", 443): ("origin.invalid", 443)},
        retries=False,
        timeout=3,
    )
    target = "https://origin.invalid/"
    if asynchronous:
        async with urllib3.AsyncProxyManager(proxy, **opts) as apm:
            r = await apm.request("GET", target)
            assert await r.data == b"ok"
    else:
        with urllib3.ProxyManager(proxy, **opts) as pm:
            assert pm.request("GET", target).data == b"ok"
    assert disabled == {HttpVersion.h2}
    assert [headers.get(b":protocol") for headers in seen] == [b"connect-udp", None]


@pytest.mark.parametrize("field", ["proxy_assert_hostname", "proxy_assert_fingerprint"])
def test_proxy_identity(
    relay: tuple[str, str, list[dict[bytes, bytes]]], field: str
) -> None:
    proxy, ca, seen = relay
    options: dict[str, typing.Any] = {
        field: "wrong.invalid" if field == "proxy_assert_hostname" else "00" * 32
    }
    with urllib3.ProxyManager(
        proxy,
        proxy_ssl_context=ssl.create_default_context(cafile=ca),
        retries=False,
        timeout=3,
        **options,
    ) as pm:
        with pytest.raises(ProxyError):
            pm.request("GET", "http://origin.invalid/")
    assert not seen


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_http3_origin_certificate_error(
    relay: tuple[str, str, list[dict[bytes, bytes]]], asynchronous: bool
) -> None:
    if _protocol.tunnel_connection_class() is None:
        pytest.skip("qh3 lacks configurable receive MTU")
    proxy, ca, seen = relay
    opts: dict[str, typing.Any] = dict(
        proxy_headers={"Proxy-Authorization": "Bearer test"},
        proxy_ssl_context=ssl.create_default_context(cafile=ca),
        ca_certs=ca,
        disabled_svn={HttpVersion.h11, HttpVersion.h2},
        retries=False,
        timeout=3,
    )
    target = "https://wrong.invalid/"
    with pytest.raises(SSLError):
        if asynchronous:
            async with urllib3.AsyncProxyManager(proxy, **opts) as apm:
                await apm.request("GET", target)
        else:
            with urllib3.ProxyManager(proxy, **opts) as pm:
                pm.request("GET", target)
    assert [headers.get(b":protocol") for headers in seen] == [b"connect-udp"]


def test_capsules() -> None:
    wire = b"\x01\x03foo\x00\x04\x00abc\x00\x02\x01X\x00\x03\x40\x00d"
    for split in range(len(wire) + 1):
        capsules = Capsules()
        assert list(capsules.feed(wire[:split])) + list(
            capsules.feed(wire[split:])
        ) == [b"abc", b"d"]
    assert list(Capsules().feed(b"\x00\x40")) == []
    assert list(Capsules().feed(b"\xc0")) == []
    with pytest.raises(OSError, match="context"):
        _datagram(b"\xc0")
    with pytest.raises(OSError, match="Oversized"):
        _datagram(bytes(65529))
    with pytest.raises(OSError, match="Oversized"):
        list(Capsules().feed(b"\x00\x80\x01\x00\x00"))


def test_tunnel_headers() -> None:
    proxy = parse_url("masque://[::1]:443")
    assert dict(_headers(proxy, {}, "::1", 80, False))[b":authority"] == b"[::1]:80"
    fields = dict(_headers(proxy, {}, "::1", 443, True))
    assert fields[b":authority"] == b"[::1]"
    assert fields[b":path"] == b"/.well-known/masque/udp/%3A%3A1/443/"
    with pytest.raises(ValueError):
        _headers(proxy, {":authority": "evil.invalid"}, "origin.invalid", 443, True)
    with pytest.raises(ValueError):
        _headers(proxy, {"X-Header": "a\r\nb"}, "origin.invalid", 443, True)


def test_local_proxy_url() -> None:
    with urllib3.ProxyManager("MASQUE+LOCALDNS://PrOxY.invalid") as pm:
        assert pm.proxy == parse_url("masque+localdns://proxy.invalid:443")


def test_invalid_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError):
        urllib3.ProxyManager("masque://proxy.invalid/path")
    with pytest.raises(ValueError):
        urllib3.AsyncProxyManager(
            "masque://proxy.invalid", use_forwarding_for_https=True
        )
    with monkeypatch.context() as no_qh3:
        no_qh3.setitem(sys.modules, "urllib3.contrib.masque", None)
        with pytest.raises(ProxySchemeUnknown):
            urllib3.ProxyManager("masque://proxy.invalid")
        with pytest.raises(ProxySchemeUnknown):
            urllib3.AsyncProxyManager("masque://proxy.invalid")
    monkeypatch.setattr("urllib3.contrib.masque._HAS_HTTP3_SUPPORT", lambda: False)
    with pytest.raises(ProxySchemeUnknown):
        urllib3.ProxyManager("masque://proxy.invalid")


def tunnel(udp: bool = True, ctx: ssl.SSLContext | None = None) -> Tunnel:
    return Tunnel(
        parse_url("masque://localhost:443"),
        ProxyConfig(ctx, False, None, None),
        {},
        ("127.0.0.1", 443),
        "example.org",
        443,
        udp,
    )


def test_wrong_proxy_tls_settings() -> None:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    with pytest.raises(OSError, match="CA certificates"):
        tunnel(ctx=ctx)
    ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    with pytest.raises(OSError, match="TLS 1.3"):
        tunnel(ctx=ctx)


def test_stream_boundaries_and_limits() -> None:
    t = tunnel(False)
    t.stream = 4
    t._event(h3_events.DataReceived(b"other", 0, False))
    t._event(h3_events.DataReceived(b"", 4, False))
    t._event(h3_events.DataReceived(b"response", 4, True))
    assert t.eof
    assert t.read(3) == b"res"
    assert t.read(30) == b"ponse"
    assert t.read(30) == b""
    t.buffered = 2**24
    with pytest.raises(OSError, match="buffer exhausted"):
        t._queue(b"data")
    udp = tunnel()
    udp.buffered = 2**24
    udp._queue(b"data")
    assert not udp.pending
    with pytest.raises(OSError, match="closed"):
        udp.stream = 0
        udp._event(h3_events.DataReceived(b"", 0, True))


def test_nonzero_stream_and_unknown_context() -> None:
    t = tunnel()
    t.native = True
    t.stream = 8
    http = Mock()
    t.http = http
    t.write(b"packet")
    http.send_datagram.assert_called_once_with(2, b"\x00packet")
    t._event(h3_events.DatagramReceived(data=b"\x00other", flow_id=1))
    t._event(h3_events.DatagramReceived(data=b"\x01ignored", flow_id=2))
    t._event(h3_events.DatagramReceived(data=b"\x00ok", flow_id=2))
    assert t.read(32) == b"ok"
    t._queue(b"packet1")
    t._queue(b"packet2")
    assert t.recv(4096) == [b"packet1", b"packet2"]
    assert t.buffered == 0
    http.send_datagram.side_effect = qh3.QuicConnectionError(
        1, None, "packet too large"
    )
    with pytest.raises(OSError, match="rejected"):
        t.write(b"x" * 1200)


def test_control_events() -> None:
    t = tunnel()
    t.stream = 4
    t._event(h3_events.GoawayReceived(8))
    with pytest.raises(OSError, match="GOAWAY"):
        t._event(h3_events.GoawayReceived(4))
    quic = Mock()
    t.quic = quic
    quic.next_event.side_effect = [qh3.quic_events.StopSendingReceived(268, 4), None]
    t.events()
    with pytest.raises(BrokenPipeError):
        t.write(b"closed")
    quic.next_event.side_effect = [qh3.quic_events.StreamReset(268, 4)]
    with pytest.raises(OSError, match="reset"):
        t.events()
    quic.next_event.side_effect = [qh3.quic_events.ConnectionTerminated(0, None, "bye")]
    with pytest.raises(OSError, match="bye"):
        t.events()
    t.stream = None
    t.http = Mock(received_settings={})
    quic.next_event.side_effect = [None]
    with pytest.raises(OSError, match="Extended CONNECT"):
        t.events()


@pytest.mark.parametrize("version", ["2.1.0", "2.1.1", "2.1.2"])
def test_tunnel_mtu_selection(monkeypatch: pytest.MonkeyPatch, version: str) -> None:
    monkeypatch.setattr(_protocol, "qh3_version", version)
    monkeypatch.delattr(QuicConfiguration, "max_udp_payload_size", raising=False)
    assert _protocol.tunnel_connection_class() is _protocol._TunnelConnection

    def protocol(tunneled: bool) -> HTTP3ProtocolAioQuicImpl:
        return HTTP3ProtocolAioQuicImpl(
            remote_address=("127.0.0.1", 443),
            server_name="localhost",
            tls_config=QuicTLSConfig(tunneled=tunneled),
        )

    assert type(protocol(False)._quic) is qh3.QuicConnection
    monkeypatch.setattr(QuicConfiguration, "max_udp_payload_size", 1472, raising=False)
    inner = protocol(True)
    assert type(inner._quic) is qh3.QuicConnection
    assert getattr(inner._configuration, "max_udp_payload_size") == 1200
    assert getattr(protocol(False)._configuration, "max_udp_payload_size") == 1472


def test_unexpected_transport_parameters(monkeypatch: pytest.MonkeyPatch) -> None:
    bridge = Mock()
    bridge.tls.handshake_extensions = [
        (0, b""),
        (qh3.tls.ExtensionType.QUIC_TRANSPORT_PARAMETERS, b"\x03\x01\x00"),
    ]
    monkeypatch.setattr(qh3.QuicConnection, "_create_tls", Mock(return_value=bridge))
    conn = _protocol._TunnelConnection(configuration=QuicConfiguration())
    with pytest.raises(OSError, match="UDP receive limit"):
        conn.connect(("127.0.0.1", 443), monotonic())


@pytest.mark.parametrize("version", ["2.1.3", "2.1.10", "2.2.0"])
def test_unknown_qh3_without_mtu(monkeypatch: pytest.MonkeyPatch, version: str) -> None:
    monkeypatch.setattr(_protocol, "qh3_version", version)
    monkeypatch.delattr(QuicConfiguration, "max_udp_payload_size", raising=False)
    with urllib3.ProxyManager("masque://localhost") as pm:
        pool = pm.connection_from_url("https://origin.invalid/")
        assert HttpVersion.h3 in pool.conn_kw["disabled_svn"]
    with urllib3.ProxyManager(
        "masque://localhost", disabled_svn={HttpVersion.h11, HttpVersion.h2}
    ) as pm:
        with pytest.raises(ProxySchemeUnsupported):
            pm.connection_from_url("https://origin.invalid/")


@pytest.mark.asyncio
async def test_cancel_during_handshake() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as silent:
        silent.bind(("127.0.0.1", 0))
        proxy = f"masque://127.0.0.1:{silent.getsockname()[1]}"
        async with urllib3.AsyncProxyManager(proxy, retries=False) as pm:
            task = asyncio.create_task(pm.request("GET", "https://origin.invalid/"))
            await asyncio.sleep(0.05)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        async with urllib3.AsyncProxyManager(proxy, retries=False, timeout=0.1) as apm:
            with pytest.raises(ProxyError, match="timed out"):
                await apm.request("GET", "https://origin.invalid/")
        with urllib3.ProxyManager(proxy, retries=False, timeout=0.1) as spm:
            with pytest.raises(ProxyError, match="timed out"):
                spm.request("GET", "https://origin.invalid/")


@pytest.mark.parametrize("udp", [False, True])
def test_tunnel_pending_mtu_error(udp: bool) -> None:
    import errno

    sock = Mock(spec=socket.socket)
    transport = Transport(sock, tunnel(udp))
    sock.getsockopt.side_effect = [errno.EMSGSIZE, errno.ECONNREFUSED]
    assert transport.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) == 0
    assert (
        transport.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) == errno.ECONNREFUSED
    )
    transport.tunnel.stopped = True
    assert transport.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) == errno.ENOTCONN


def test_tunnel_socket() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        t = SyncTransport(sock, tunnel())
        with pytest.raises(OSError):
            t.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        with pytest.raises(OSError):
            t.getsockopt(socket.IPPROTO_TCP, 1)
        t.close()
        assert t.fileno() == -1
        t.close()


@pytest.mark.asyncio
async def test_tunnel_tls_eof() -> None:
    transport = AsyncTransport(Mock(), tunnel(False))
    transport.settimeout(None)
    transport.tunnel.quic = Mock(
        get_timer=Mock(return_value=None), datagrams_to_send=Mock(return_value=[])
    )
    transport._ssl = ssl
    obj = Mock()
    transport.sslobj = obj
    transport.outgoing = ssl.MemoryBIO()
    transport.incoming = ssl.MemoryBIO()
    obj.read.side_effect = [ssl.SSLWantReadError(), ssl.SSLEOFError()]
    obj.do_handshake.side_effect = ssl.SSLEOFError()
    transport.tunnel.ready = transport.tunnel.eof = True
    assert await transport.recv(10) == b""
    assert transport.incoming.eof
    with pytest.raises(ssl.SSLEOFError):
        await transport._tls_io(obj.do_handshake)
    transport.getpeercert(binary_form=True)
    obj.getpeercert.assert_called_once_with(True)


@pytest.mark.parametrize(
    "error, expected", [(RuntimeError, RuntimeError), (SSLError, ProxyError)]
)
def test_failed_setup_closes_socket(
    monkeypatch: pytest.MonkeyPatch, error: type[Exception], expected: type[Exception]
) -> None:
    def failed(*args: typing.Any) -> None:
        raise error("interrupted")

    monkeypatch.setattr("urllib3.contrib.masque._Route.tunnel", failed)
    with urllib3.ProxyManager("masque://127.0.0.1:443", retries=False) as pm:
        with pytest.raises(expected, match="interrupted"):
            pm.request("GET", "https://origin.invalid/")


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_expired_proxy_reopens_before_http2_write(
    relay: tuple[str, str, list[dict[bytes, bytes]]],
    asynchronous: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url, ca, seen = relay
    opts: dict[str, typing.Any] = dict(
        proxy_headers={"Proxy-Authorization": "Bearer test"},
        proxy_ssl_context=ssl.create_default_context(cafile=ca),
        ca_certs=ca,
        disabled_svn={HttpVersion.h11, HttpVersion.h3},
        retries=False,
        timeout=3,
        background_watch_delay=None,
        maxsize=1,
        block=True,
    )

    # Advance only the client side of the outer QUIC connection.
    def expire() -> None:
        for module in (
            "urllib3.contrib.masque",
            "urllib3.contrib.masque._transport",
            "urllib3.contrib.masque._protocol",
        ):
            monkeypatch.setattr(module + ".monotonic", lambda: monotonic() + 60)

    target = "https://origin.invalid/"
    if asynchronous:
        async with urllib3.AsyncProxyManager(url, **opts) as apm:
            ar = await apm.request("GET", target, preload_content=False)
            assert ar.version == 20
            assert ar.connection is not None
            transport = ar.connection.sock
            assert await ar.read() == b"ok"
            expire()
            assert (await apm.request("GET", target)).status == 200
    else:
        with urllib3.ProxyManager(url, **opts) as pm:
            r = pm.request("GET", target, preload_content=False)
            assert r.version == 20
            assert r.connection is not None and isinstance(
                r.connection.sock, SSLTransport
            )
            transport = r.connection.sock.socket
            assert r.read() == b"ok"
            expire()
            assert pm.request("GET", target).status == 200
    assert isinstance(transport, Transport) and transport.closed
    assert len(seen) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("silent_first", [False, True])
async def test_proxy_address_fallback(
    relay: tuple[str, str, list[dict[bytes, bytes]]],
    asynchronous: bool,
    silent_first: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url, ca, seen = relay
    port = parse_url(url).port
    assert port
    proxy = f"masque://proxy.invalid:{port}"
    target = "http://origin.invalid/"
    opts: dict[str, typing.Any] = dict(
        proxy_headers={"Proxy-Authorization": "Bearer test"} if silent_first else {},
        proxy_ssl_context=ssl.create_default_context(cafile=ca),
        retries=False,
        timeout=2,
        happy_eyeballs=True,
    )
    lookups = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as silent:
        silent.bind(("127.0.0.1", 0))

        def lookup(
            host: str, *args: typing.Any, **kwargs: typing.Any
        ) -> list[typing.Any]:
            lookups.append(host)
            active = ("127.0.0.1", port)
            addresses = (
                (silent.getsockname(), active) if silent_first else (active, active)
            )
            return [
                (socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP, "", addr)
                for addr in addresses
            ]

        async def async_lookup(
            *args: typing.Any, **kwargs: typing.Any
        ) -> list[typing.Any]:
            return lookup(*args, **kwargs)

        if asynchronous:
            async with urllib3.AsyncProxyManager(proxy, **opts) as apm:
                monkeypatch.setattr(apm._resolver, "getaddrinfo", async_lookup)
                if silent_first:
                    assert (await apm.request("GET", target)).status == 200
                else:
                    with pytest.raises(ProxyError, match="407"):
                        await apm.request("GET", target)
        else:
            with urllib3.ProxyManager(proxy, **opts) as pm:
                monkeypatch.setattr(pm._resolver, "getaddrinfo", lookup)
                if silent_first:
                    assert pm.request("GET", target).status == 200
                else:
                    with pytest.raises(ProxyError, match="407"):
                        pm.request("GET", target)
        if silent_first:
            silent.settimeout(1)
            assert silent.recv(65535)
    assert lookups == ["proxy.invalid"]
    assert len(seen) == 1


def test_outer_quic_error_is_a_socket_error() -> None:
    t = tunnel(False)
    t.stream = 0
    exc = qh3.QuicConnectionError(1, None, "connection is closed")
    t.http = Mock()
    t.http.send_data.side_effect = exc
    t.quic = Mock()
    t.quic.receive_datagram.side_effect = exc
    t.quic.get_timer.return_value = None
    t.quic.datagrams_to_send.side_effect = exc
    for op in (lambda: t.write(b"goodbye"), lambda: t.receive(b"packet"), t.packets):
        with pytest.raises(OSError) as caught:
            op()
        assert caught.value.__cause__ is exc
    t.quic.get_timer.return_value = 0
    t.quic.handle_timer.side_effect = exc
    assert not t.is_alive()
    assert not t.is_alive()
