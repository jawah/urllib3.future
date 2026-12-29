"""Socket adapters for a single MASQUE tunnel."""

from __future__ import annotations

import errno
import socket
import typing
from time import monotonic

from qh3 import QuicConnectionError

from ..ssa._gro import (
    DatagramReadAhead,
    _MSG_TOO_BIG_ERRNOS,
    _sock_has_gro,
    sync_recv_dgram,
    sync_send_dgram,
)
from ._protocol import Tunnel

# Keep large uploads from filling qh3's stream send queue.
_HIGH_WATER = 256 * 1024


class Transport:
    def __init__(self, sock: typing.Any, tunnel: Tunnel) -> None:
        self.sock = sock
        self.tunnel = tunnel
        self.type = socket.SOCK_DGRAM if tunnel.udp else socket.SOCK_STREAM
        self.timeout: float | None = sock.gettimeout()
        self.closed = False

    def fileno(self) -> int:
        return -1 if self.closed else int(self.sock.fileno())

    def getpeername(self) -> tuple[str, int]:
        return self.tunnel.peer

    def getsockopt(self, level: int, opt: int, *args: int) -> int:
        if level == socket.SOL_SOCKET and opt == socket.SO_ERROR:
            if not self.tunnel.is_alive():
                return errno.ENOTCONN
            # Both CONNECT and CONNECT-UDP use a UDP socket to reach the proxy.
            err = int(self.sock.getsockopt(level, opt))
            return 0 if err in _MSG_TOO_BIG_ERRNOS else err
        raise OSError("Socket option unavailable on MASQUE tunnel")

    def setsockopt(self, *args: typing.Any) -> None:
        raise OSError("Socket option unavailable on MASQUE tunnel")

    def gettimeout(self) -> float | None:
        return self.timeout

    def settimeout(self, value: float | None) -> None:
        self.timeout = value

    def deadline(self) -> float | None:
        return monotonic() + self.timeout if self.timeout is not None else None

    def _done(self, read: bool) -> bool:
        if not self.tunnel.ready:
            return False
        if read:
            return self.tunnel.eof or bool(self.tunnel.pending)
        return (
            self.tunnel.udp and self.tunnel.native
        ) or self.tunnel.quic.get_send_buffer_size() < _HIGH_WATER

    def shutdown(self, how: int) -> None:
        self.close()

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            self.tunnel.quic.close()
            self._shutdown()
        except (OSError, QuicConnectionError):
            pass
        finally:
            self.sock.close()

    def _shutdown(self) -> None:
        raise NotImplementedError


class SyncTransport(Transport):
    def __init__(self, sock: socket.socket, tunnel: Tunnel) -> None:
        super().__init__(sock, tunnel)
        self._gro = _sock_has_gro(sock)
        self._ahead = DatagramReadAhead(sock)

    def _shutdown(self) -> None:
        self._ahead.close()
        for packet in self.tunnel.packets():
            sync_send_dgram(self.sock, packet)

    def drive(self, deadline: float | None, read: bool = False) -> None:
        while True:
            packets = self.tunnel.packets()
            if packets:
                self.sock.settimeout(self.timeout)
                for packet in packets:
                    sync_send_dgram(self.sock, packet)
            if self._done(read):
                return
            self.sock.settimeout(self.tunnel.wait(deadline))
            try:
                packet_in = sync_recv_dgram(
                    self.sock, 65535, gro=self._gro, burst=True, read_ahead=self._ahead
                )
            except socket.timeout:
                continue
            self.tunnel.receive(packet_in)

    def recv(self, size: int) -> bytes | list[bytes]:
        if not self.tunnel.pending:
            self.drive(self.deadline(), True)
        return self.tunnel.recv(size)

    def send(self, data: bytes) -> int:
        self.tunnel.write(data)
        self.drive(self.deadline())
        return len(data)

    def sendall(self, data: bytes) -> None:
        deadline = self.deadline()
        for start in range(0, len(data), 65536):
            self.tunnel.write(data[start : start + 65536])
            self.drive(deadline)
