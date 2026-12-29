"""HTTP/3 proxy transport. Each origin connection owns one tunnel."""

from __future__ import annotations

import socket
import typing
from time import monotonic

from qh3 import QuicConnection, QuicConnectionError

from ..._async.connection import AsyncHTTPConnection, AsyncHTTPSConnection
from ..._async.connectionpool import AsyncHTTPConnectionPool, AsyncHTTPSConnectionPool
from ..._typing import ProxyConfig
from ...backend import HttpVersion
from ...backend._async.hface import _HAS_DGRAM_SUPPORT, AsyncHfaceBackend
from ...backend.hface import _HAS_HTTP3_SUPPORT, HfaceBackend
from ...connection import HTTPConnection, HTTPSConnection
from ...connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from ...exceptions import (
    MustDowngradeError,
    ProxyError,
    ProxySchemeUnknown,
    ProxySchemeUnsupported,
    SSLError,
)
from ...util.ssl_ import is_ipaddress
from ...util.url import Url
from ..resolver._async.system import SystemResolver as AsyncSystemResolver
from ..resolver.system import SystemResolver
from ..ssa import AsyncSocket
from ._async import AsyncTransport
from ._protocol import ConnectUDPUnsupported, Tunnel, tunnel_connection_class
from ._transport import SyncTransport, Transport


class _Dial:
    """UDP connect can succeed for an unreachable peer. Try one address per handshake."""

    def __init__(self, conn: typing.Any) -> None:
        super().__init__()
        self.conn = conn
        self.deadline = monotonic() + conn.timeout if conn.timeout is not None else None
        self.remaining: list[typing.Any] | None = None
        self.targets: list[str] = []
        if conn.proxy.scheme == "masque" or is_ipaddress(conn._dns_host.strip("[]")):
            self.targets.append(conn._dns_host)

    def resolve_target(self) -> typing.Any:
        conn = self.conn
        return conn._resolver.getaddrinfo(
            conn._dns_host,
            conn.port or conn.default_port,
            conn._socket_family,
            conn.socket_kind,
        )

    def set_targets(self, records: list[typing.Any]) -> None:
        for record in records:
            ip = record[4][0]
            try:
                socket.inet_pton(record[0], ip)
            except OSError:
                continue
            if ip not in self.targets:
                self.targets.append(ip)
        if not self.targets:
            raise socket.gaierror(f"No IP address for {self.conn._dns_host}")

    def next_address(self) -> list[typing.Any]:
        if self.deadline is not None and monotonic() >= self.deadline:
            raise socket.timeout("MASQUE operation timed out")
        return self.remaining[:1] if self.remaining else []

    def retry(self, sock: typing.Any, error: BaseException) -> bool:
        if sock is not None:
            sock.close()
        if (
            isinstance(error, ConnectUDPUnsupported)
            and not {HttpVersion.h11, HttpVersion.h2} <= self.conn.disabled_svn
        ):
            # Retry via CONNECT on this proxy only when TCP is allowed.
            raise MustDowngradeError(str(error)) from error
        if (
            self.remaining
            and isinstance(error, OSError)
            and (self.deadline is None or monotonic() < self.deadline)
        ):
            tunnel = sock.tunnel if isinstance(sock, Transport) else None
            if sock is None or (tunnel is not None and tunnel.reply_by is not None):
                self.remaining.pop(0)
                if self.remaining:
                    return True
            elif tunnel is not None and len(self.targets) > 1:
                # Keep the working proxy address and try the next destination.
                if tunnel.status in (502, 504) or (
                    isinstance(error, socket.timeout) and tunnel.stream is not None
                ):
                    self.targets.pop(0)
                    return True
        if isinstance(error, (OSError, QuicConnectionError, SSLError, ValueError)):
            raise ProxyError("Unable to establish MASQUE tunnel", error) from error
        return False


class _ProxyResolver(_Dial, SystemResolver):
    def getaddrinfo(self, *args: typing.Any, **kwargs: typing.Any) -> list[typing.Any]:
        if not self.targets:
            self.set_targets(self.resolve_target())
        if self.remaining is None:
            self.remaining = list(self.conn._resolver.getaddrinfo(*args, **kwargs))
        return self.next_address()


class _AsyncProxyResolver(_Dial, AsyncSystemResolver):
    async def getaddrinfo(  # type: ignore[override]
        self, *args: typing.Any, **kwargs: typing.Any
    ) -> list[typing.Any]:
        if not self.targets:
            self.set_targets(await self.resolve_target())
        if self.remaining is None:
            self.remaining = list(
                await self.conn._resolver.getaddrinfo(*args, **kwargs)
            )
        return self.next_address()


class _Route(typing.NamedTuple):
    proxy: Url
    config: ProxyConfig
    headers: typing.Mapping[str, str]

    def connect(self, dial: _ProxyResolver | _AsyncProxyResolver) -> typing.Any:
        conn = dial.conn
        assert self.proxy.host and self.proxy.port
        return dial.create_connection(
            (self.proxy.host.strip("[]"), self.proxy.port),
            conn.timeout,
            source_address=conn.source_address,
            socket_options=conn.socket_options,
            socket_kind=socket.SOCK_DGRAM,
            quic_upgrade_via_dns_rr=False,
            timing_hook=lambda times: setattr(conn, "_connect_timings", times),
            default_socket_family=conn._socket_family,
        )

    def tunnel(self, dial: _Dial, sock: typing.Any) -> Tunnel:
        conn = dial.conn
        conn._tunnel_scheme = "masque"
        tunnel = Tunnel(
            *self,
            sock.getpeername()[:2],
            dial.targets[0],
            conn.port or conn.default_port,
            conn.socket_kind == socket.SOCK_DGRAM,
        )
        tunnel.more_targets = len(dial.targets) > 1
        if dial.remaining and len(dial.remaining) > 1:
            # Give a silent first hop one second, reserving time for the next IP.
            now = monotonic()
            tunnel.reply_by = now + (
                1.0 if dial.deadline is None else min(1.0, (dial.deadline - now) / 2)
            )
        return tunnel


class _Proxied:
    def __init__(self, *args: typing.Any, masque: _Route, **kwargs: typing.Any) -> None:
        self._route = masque
        kwargs["proxy"] = masque.proxy
        kwargs["proxy_config"] = masque.config
        super().__init__(*args, **kwargs)

    @property
    def proxy_is_forwarding(self) -> bool:
        return False

    @property
    def proxy_is_tunneling(self) -> bool:
        return True


class _Connection(_Proxied, HTTPConnection):
    def _new_conn(self) -> socket.socket:
        HfaceBackend._new_conn(self)
        dial = _ProxyResolver(self)
        while True:
            sock = None
            try:
                sock = self._route.connect(dial)
                tunnel = self._route.tunnel(dial, sock)
                sock = SyncTransport(sock, tunnel)
                sock.drive(dial.deadline)
                self._has_connected_to_proxy = True
                self.proxy_is_verified = tunnel.verified
                return typing.cast(socket.socket, sock)
            except BaseException as e:
                if not dial.retry(sock, e):
                    raise


class _AsyncConnection(_Proxied, AsyncHTTPConnection):
    async def _new_conn(self) -> AsyncSocket:  # type: ignore[override]
        await AsyncHfaceBackend._new_conn(self)
        dial = _AsyncProxyResolver(self)
        while True:
            sock = None
            try:
                sock = await self._route.connect(dial)
                tunnel = self._route.tunnel(dial, sock)
                sock = AsyncTransport(sock, tunnel)
                await sock.drive(dial.deadline)
                self._has_connected_to_proxy = True
                self.proxy_is_verified = tunnel.verified
                return typing.cast(AsyncSocket, sock)
            except BaseException as e:
                if not dial.retry(sock, e):
                    raise


class _TLSConnection(_Connection, HTTPSConnection):
    pass


class _AsyncTLSConnection(_AsyncConnection, AsyncHTTPSConnection):
    pass


class _Pool:
    def __init__(
        self,
        *args: typing.Any,
        _proxy: Url,
        _proxy_config: ProxyConfig,
        _proxy_headers: typing.Mapping[str, str],
        **kwargs: typing.Any,
    ) -> None:
        # The MASQUE dialer handles proxy and destination addresses separately.
        kwargs["happy_eyeballs"] = False
        disabled = set(kwargs.get("disabled_svn") or ())
        if tunnel_connection_class() is None:
            if {HttpVersion.h11, HttpVersion.h2} <= disabled:
                raise ProxySchemeUnsupported(
                    "This qh3 version cannot limit UDP payloads for HTTP/3 over MASQUE"
                )
            disabled.add(HttpVersion.h3)
        kwargs["disabled_svn"] = disabled
        kwargs["masque"] = _Route(_proxy, _proxy_config, _proxy_headers)
        super().__init__(*args, **kwargs)


class _HTTPPool(_Pool, HTTPConnectionPool):
    ConnectionCls = _Connection


class _HTTPSPool(_Pool, HTTPSConnectionPool):
    ConnectionCls = _TLSConnection


class _AsyncHTTPPool(_Pool, AsyncHTTPConnectionPool):
    ConnectionCls = _AsyncConnection


class _AsyncHTTPSPool(_Pool, AsyncHTTPSConnectionPool):
    ConnectionCls = _AsyncTLSConnection


def pool_classes(
    proxy: Url, config: ProxyConfig, *, asynchronous: bool
) -> dict[str, typing.Any]:
    if (
        not _HAS_HTTP3_SUPPORT()
        or (asynchronous and not _HAS_DGRAM_SUPPORT)
        or not hasattr(QuicConnection, "get_send_buffer_size")
        or not hasattr(QuicConnection, "receive_many_datagrams")
    ):
        raise ProxySchemeUnknown(proxy.scheme)
    if (
        not proxy.host
        or proxy.path not in ("", None, "/")
        or proxy.query
        or proxy.fragment
    ):
        raise ValueError(f"Expected {proxy.scheme}://hostname[:port]")
    if config.use_forwarding_for_https:
        raise ValueError("MASQUE requires tunneling for HTTPS")
    if asynchronous:
        return {"http": _AsyncHTTPPool, "https": _AsyncHTTPSPool}
    return {"http": _HTTPPool, "https": _HTTPSPool}
