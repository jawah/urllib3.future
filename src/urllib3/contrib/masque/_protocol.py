"""One CONNECT stream per proxy connection. All I/O belongs to the caller."""

from __future__ import annotations

import re
import socket
import ssl
import typing
from collections import deque
from time import monotonic
from urllib.parse import quote

from qh3 import (
    __version__ as qh3_version,
    H3Connection,
    QuicConfiguration,
    QuicConnection,
    QuicConnectionError,
    h3_events,
    quic_events,
)
from qh3.h3.connection import Setting

from ..._typing import ProxyConfig
from ...util.ssl_ import _get_ca_certs
from ...util.url import Url

if typing.TYPE_CHECKING:
    from qh3.quic.tls_bridge import QuicTlsBridge

_MAX_BUFFER = 4 * 1024 * 1024
_MAX_UDP = 65527


def tunnel_connection_class() -> type[QuicConnection] | None:
    if hasattr(QuicConfiguration, "max_udp_payload_size"):
        return QuicConnection
    # Keep the private TLS hook limited to these qh3 releases.
    if qh3_version in ("2.1.0", "2.1.1", "2.1.2"):
        return _TunnelConnection
    return None


class _TunnelConnection(QuicConnection):
    """Limit the inner connection's advertised UDP payload before TLS starts."""

    def _create_tls(self, remote_source_cid: bytes | None) -> QuicTlsBridge:
        from qh3._hazmat import Buffer, encode_uint_var
        from qh3.tls import ExtensionType

        bridge = super()._create_tls(remote_source_cid)
        extensions = bridge.tls.handshake_extensions
        for index, (kind, data) in enumerate(extensions):
            if kind != ExtensionType.QUIC_TRANSPORT_PARAMETERS:
                continue
            buf = Buffer(data=data)
            while not buf.eof():
                param = buf.pull_uint_var()
                size = buf.pull_uint_var()
                start = buf.tell()
                if param == 0x03:  # max_udp_payload_size (RFC 9000, section 18.2)
                    if size != 2 or buf.pull_uint_var() != 1472:
                        break
                    # Preserve all other parameters, including GREASE.
                    data = data[:start] + encode_uint_var(1200) + data[start + size :]
                    extensions[index] = (kind, data)
                    return bridge
                buf.seek(start + size)
        raise OSError("Unable to set the MASQUE tunnel's UDP receive limit")


class ConnectUDPUnsupported(OSError):
    """The proxy cannot tunnel UDP, but may support TCP."""


def _varint(data: bytearray | bytes, start: int) -> tuple[int, int] | None:
    if start >= len(data):
        return None
    size = 1 << (data[start] >> 6)
    end = start + size
    if end > len(data):
        return None
    return int.from_bytes(data[start:end], "big") & ((1 << (8 * size - 2)) - 1), end


def _datagram(data: bytes) -> bytes | None:
    # RFC 9298, section 5. Context zero carries the original UDP payload.
    if data.startswith(b"\x00") and len(data) <= _MAX_UDP + 1:
        return data[1:]
    context = _varint(data, 0)
    if context is None:
        raise OSError("Missing MASQUE context ID")
    if context[0]:
        return None
    payload = data[context[1] :]
    if len(payload) > _MAX_UDP:
        raise OSError("Oversized MASQUE datagram")
    return payload


class Capsules:
    """Parse DATAGRAM capsules across arbitrary DATA frame boundaries."""

    def __init__(self) -> None:
        self.buffer = bytearray()
        self.skip = 0

    def feed(self, data: bytes) -> typing.Iterator[bytes]:
        if self.skip:
            consumed = min(self.skip, len(data))
            self.skip -= consumed
            data = data[consumed:]
        self.buffer.extend(data)
        while self.buffer:
            kind = _varint(self.buffer, 0)
            if kind is None:
                return
            size = _varint(self.buffer, kind[1])
            if size is None:
                return
            length, start = size
            end = start + length
            if kind[0] != 0:
                self.skip = max(0, end - len(self.buffer))
                del self.buffer[:end]
                continue
            if length > _MAX_UDP + 8:
                raise OSError("Oversized MASQUE capsule")
            if len(self.buffer) < end:
                return
            payload = _datagram(bytes(self.buffer[start:end]))
            del self.buffer[:end]
            if payload is not None:
                yield payload


def _headers(
    proxy: Url, headers: typing.Mapping[str, str], host: str, port: int, udp: bool
) -> list[tuple[bytes, bytes]]:
    result = [(b":method", b"CONNECT")]
    host = host.strip("[]")
    if udp:
        authority = proxy.host if proxy.port == 443 else f"{proxy.host}:{proxy.port}"
        path = f"/.well-known/masque/udp/{quote(host, safe='')}/{port}/"
        result.extend(
            [
                (b":protocol", b"connect-udp"),
                (b":scheme", b"https"),
                (b":authority", str(authority).encode("ascii")),
                (b":path", path.encode("ascii")),
                (b"capsule-protocol", b"?1"),
            ]
        )
    else:
        authority = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
        result.append((b":authority", authority.encode("ascii")))
    for name, value in headers.items():
        key = name.lower().encode("ascii")
        raw = value.encode("latin-1") if isinstance(value, str) else value
        if (
            not re.fullmatch(rb"[!#$%&'*+.^_`|~0-9a-z-]+", key)
            or re.search(rb"[\x00\r\n]", raw)
            or key
            in (
                b"connection",
                b"host",
                b"content-length",
                b"transfer-encoding",
                b"capsule-protocol",
                b"proxy-connection",
                b"upgrade",
                b"keep-alive",
            )
        ):
            raise ValueError(f"Invalid MASQUE header: {name}")
        result.append((key, raw))
    return result


class Tunnel:
    def __init__(
        self,
        proxy: Url,
        config: ProxyConfig,
        headers: typing.Mapping[str, str],
        peer: tuple[str, int],
        host: str,
        port: int,
        udp: bool,
    ) -> None:
        assert proxy.host
        ctx = config.ssl_context
        if ctx is not None and (
            int(ctx.options) & int(ssl.OP_NO_TLSv1_3)
            or 0 < ctx.maximum_version < ssl.TLSVersion.TLSv1_3
        ):
            raise OSError("MASQUE requires TLS 1.3")
        cadata = None
        if ctx is not None and ctx.verify_mode != ssl.CERT_NONE:
            roots = _get_ca_certs(ctx)
            if not roots:
                raise OSError(
                    "MASQUE needs a proxy SSL context with loaded CA certificates"
                )
            cadata = "".join(ssl.DER_cert_to_PEM_cert(der) for der in roots).encode()
        self.udp = udp
        self.peer = peer
        self.headers = _headers(proxy, headers, host, port, udp)
        self.verified = ctx is None or ctx.verify_mode != ssl.CERT_NONE
        self.quic = QuicConnection(
            configuration=QuicConfiguration(
                is_client=True,
                alpn_protocols=["h3"],
                server_name=config.assert_hostname or proxy.host.strip("[]"),
                verify_mode=ssl.CERT_REQUIRED if self.verified else ssl.CERT_NONE,
                verify_hostname=config.assert_hostname is not False,
                assert_fingerprint=config.assert_fingerprint,
                cadata=cadata,
            )
        )
        self.quic.connect(peer, now=monotonic())
        self.http = H3Connection(self.quic)
        self.stream: int | None = None
        self.native = False
        self.status: int | None = None
        self.more_targets = False
        self.connect_by: float | None = None
        self.ready = self.eof = self.stopped = False
        self.reply_by: float | None = None
        self.capsules = Capsules()
        self.pending: deque[bytes] = deque()
        self.buffered = 0

    def _queue(self, data: bytes) -> None:
        if not data:
            return
        if self.buffered + len(data) > _MAX_BUFFER or len(self.pending) >= 4096:
            if self.udp:
                return
            raise OSError("MASQUE receive buffer exhausted")
        self.pending.append(data)
        self.buffered += len(data)

    def recv(self, size: int) -> bytes | list[bytes]:
        if self.udp and len(self.pending) > 1:
            # Preserve packet boundaries without another socket read.
            packets = list(self.pending)
            self.pending.clear()
            self.buffered = 0
            return packets
        return self.read(size)

    def read(self, size: int) -> bytes:
        if not self.pending:
            return b""
        data = self.pending.popleft()
        if not self.udp and len(data) > size:
            self.pending.appendleft(data[size:])
            data = data[:size]
        self.buffered -= len(data)
        return data

    def _event(self, event: h3_events.H3Event) -> None:
        if isinstance(event, h3_events.DatagramReceived):
            if (
                self.udp
                and self.native
                and self.stream is not None
                and event.flow_id == self.stream // 4
            ):
                payload = _datagram(event.data)
                if payload is not None:
                    self._queue(payload)
        elif isinstance(event, h3_events.GoawayReceived):
            if self.stream is None or event.stream_id <= self.stream:
                raise OSError("MASQUE proxy refused the tunnel (GOAWAY)")
        elif isinstance(event, (h3_events.HeadersReceived, h3_events.DataReceived)):
            if event.stream_id != self.stream:
                return
            if isinstance(event, h3_events.HeadersReceived):
                status = self.status = int(dict(event.headers).get(b":status", b"0"))
                if self.udp and status in (405, 501):
                    raise ConnectUDPUnsupported(
                        f"CONNECT-UDP rejected with status {status}"
                    )
                if not 200 <= status < 300 or event.stream_ended:
                    raise OSError(f"MASQUE tunnel failed with status {status}")
                self.ready = True
            elif self.udp:
                for payload in self.capsules.feed(event.data):
                    self._queue(payload)
            else:
                self._queue(event.data)
            if event.stream_ended:
                if self.udp:
                    raise OSError("Proxy closed the MASQUE UDP tunnel")
                self.eof = True

    def receive(self, data: bytes | list[bytes]) -> None:
        now = monotonic()
        self.reply_by = None
        try:
            if isinstance(data, list):
                self.quic.receive_many_datagrams(data, self.peer, now)
            else:
                self.quic.receive_datagram(data, self.peer, now)
            self.events()
        except QuicConnectionError as exc:
            raise OSError("MASQUE receive failed") from exc

    def events(self) -> None:
        while True:
            event = self.quic.next_event()
            if event is None:
                break
            if isinstance(event, quic_events.ConnectionTerminated):
                self.stopped = True
                raise OSError(
                    f"MASQUE connection closed ({event.error_code}): {event.reason_phrase}"
                )
            if (
                isinstance(event, quic_events.StopSendingReceived)
                and event.stream_id == self.stream
            ):
                # A proxy can stop request data before sending its final status.
                self.stopped = True
                continue
            if (
                isinstance(event, quic_events.StreamReset)
                and event.stream_id == self.stream
            ):
                self.stopped = True
                raise OSError(f"MASQUE tunnel reset ({event.error_code})")
            for h3 in self.http.handle_event(event):
                self._event(h3)
        if self.stream is None and self.http.received_settings is not None:
            settings = self.http.received_settings
            if self.udp and not settings.get(Setting.ENABLE_CONNECT_PROTOCOL):
                raise ConnectUDPUnsupported(
                    "MASQUE proxy does not support Extended CONNECT"
                )
            self.native = bool(settings.get(Setting.H3_DATAGRAM))
            self.stream = self.quic.get_next_available_stream_id()
            self.http.send_headers(self.stream, self.headers, end_stream=False)

    def write(self, data: bytes) -> None:
        assert self.stream is not None
        if self.stopped:
            raise BrokenPipeError("Proxy stopped receiving tunnel data")
        try:
            if self.udp:
                data = b"\x00" + data
                if self.native:
                    self.http.send_datagram(self.stream // 4, data)
                    return
                # Inner QUIC packets fit in a two-byte QUIC varint.
                data = b"\x00" + (0x4000 | len(data)).to_bytes(2, "big") + data
            self.http.send_data(self.stream, data, end_stream=False)
        except QuicConnectionError as exc:
            raise OSError("Proxy rejected MASQUE write") from exc

    def _service_timer(self, now: float) -> None:
        timer = self.quic.get_timer()
        if timer is not None and timer <= now:
            self.quic.handle_timer(now)
            self.events()

    def is_alive(self) -> bool:
        # A connected UDP socket can outlive the proxy's QUIC connection.
        try:
            self._service_timer(monotonic())
        except (OSError, QuicConnectionError):
            self.stopped = True
        return not (self.eof or self.stopped)

    def packets(self) -> list[bytes]:
        now = monotonic()
        try:
            self._service_timer(now)
            return [packet for packet, _ in self.quic.datagrams_to_send(now)]
        except QuicConnectionError as exc:
            raise OSError("MASQUE transmit failed") from exc

    def wait(self, deadline: float | None) -> float | None:
        timer = self.quic.get_timer()
        now = monotonic()
        if self.reply_by is not None:
            deadline = self.reply_by
        elif (
            self.more_targets
            and not self.ready
            and self.stream is not None
            and deadline is not None
        ):
            # Reserve time for the next destination only once CONNECT is sent.
            if self.connect_by is None:
                self.connect_by = now + (deadline - now) / 2
            deadline = self.connect_by
        if deadline is not None:
            if now >= deadline:
                raise socket.timeout("MASQUE operation timed out")
            timer = min(timer, deadline) if timer is not None else deadline
        return max(1e-6, timer - now) if timer is not None else None
