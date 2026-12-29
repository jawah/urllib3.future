from __future__ import annotations

import socket
import typing

from ...util.ssltransport import _wrap_bio
from ..anytls import ssl
from ._transport import Transport


class AsyncTransport(Transport):
    def _shutdown(self) -> None:
        # Queue CONNECTION_CLOSE before AsyncSocket closes the UDP transport.
        self.sock._writer.write(self.tunnel.packets())

    async def wait_for_close(self) -> None:
        await self.sock.wait_for_close()

    def read_ready(self) -> bool:
        return bool(self.tunnel.pending) or bool(self.sock.read_ready())

    async def drive(self, deadline: float | None, read: bool = False) -> None:
        while True:
            packets = self.tunnel.packets()
            if packets:
                await self.sock.sendall(packets)
            if self._done(read):
                return
            self.sock.settimeout(self.tunnel.wait(deadline))
            try:
                data = await self.sock.recv(65535)
            except socket.timeout:
                continue
            self.tunnel.receive(data)

    async def _tls_io(
        self, fn: typing.Callable[..., typing.Any], *args: typing.Any
    ) -> typing.Any:
        deadline = self.deadline()
        while True:
            need_read = False
            try:
                result = fn(*args)
            except self._ssl.SSLWantReadError:
                need_read = True
            except self._ssl.SSLEOFError:
                if fn == self.sslobj.read:
                    return b""
                raise
            if self.outgoing.pending:
                self.tunnel.write(self.outgoing.read())
                await self.drive(deadline)
            if not need_read:
                return result
            await self.drive(deadline, True)
            data = self.tunnel.read(65536)
            if data:
                self.incoming.write(data)
            else:
                self.incoming.write_eof()

    async def wrap_socket(
        self, ctx: ssl.SSLContext, *, server_hostname: str | None = None
    ) -> AsyncTransport:
        self._ssl, self.incoming, self.outgoing, self.sslobj = _wrap_bio(
            ctx, server_hostname
        )
        self.context = ctx
        await self._tls_io(self.sslobj.do_handshake)
        return self

    def selected_alpn_protocol(self) -> str | None:
        return self.sslobj.selected_alpn_protocol()

    def getpeercert(self, binary_form: bool = False) -> typing.Any:
        return self.sslobj.getpeercert(binary_form)

    async def recv(self, size: int) -> bytes | list[bytes]:
        if hasattr(self, "sslobj"):
            return typing.cast(bytes, await self._tls_io(self.sslobj.read, size))
        if not self.tunnel.pending:
            await self.drive(self.deadline(), True)
        return self.tunnel.recv(size)

    async def sendall(self, data: bytes | list[bytes]) -> None:
        deadline = self.deadline()
        if self.tunnel.udp:
            for packet in data if isinstance(data, list) else [data]:
                self.tunnel.write(packet)
            await self.drive(deadline)
            return
        assert not isinstance(data, list)
        for start in range(0, len(data), 65536):
            part = data[start : start + 65536]
            if hasattr(self, "sslobj"):
                while part:
                    written = await self._tls_io(self.sslobj.write, part)
                    part = part[written:]
            else:
                self.tunnel.write(part)
                await self.drive(deadline)
