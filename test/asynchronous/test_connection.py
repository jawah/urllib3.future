from __future__ import annotations

import socket
import typing
from types import SimpleNamespace
from unittest import mock

import pytest

from urllib3._async.connection import AsyncHTTPConnection
from urllib3._collections import HTTPHeaderDict
from urllib3.backend import HttpVersion
from urllib3.backend._async.hface import AsyncHfaceBackend


class TestConnection:
    @pytest.mark.asyncio
    async def test_unix_peer_is_not_an_ip_destination(self) -> None:
        conn = AsyncHTTPConnection("localhost")
        sock = mock.Mock(spec=socket.socket, type=socket.SOCK_STREAM)
        sock.getpeername.return_value = "/tmp/app.sock"
        conn.sock = sock
        await conn._post_conn()
        assert conn.conn_info is not None
        assert conn.conn_info.destination_address is None

    @pytest.mark.asyncio
    async def test_putheader_preserves_multiple_values(self) -> None:
        from urllib3.contrib.hface.protocols.http1._h11 import HTTP1ProtocolHyperImpl

        conn = AsyncHTTPConnection("localhost")
        conn.sock = mock.MagicMock()
        conn._protocol = HTTP1ProtocolHyperImpl()
        conn._svn = HttpVersion.h11
        sent = []

        async def sendall(data: bytes) -> None:
            sent.append(data)

        conn.sock.sendall = sendall
        conn.putrequest("GET", "/")
        conn.putheader("x-item", "first", "second")
        await conn.endheaders()
        wire = b"".join(sent)
        assert b"x-item: first\r\nx-item: second\r\n" in wire.lower()

    @pytest.mark.asyncio
    async def test_async_new_conn_receives_ech_config(self) -> None:
        ech_config = b"ech-config"
        sock = mock.MagicMock(type=socket.SOCK_STREAM)
        resolver = mock.MagicMock()

        async def create_connection(*args: typing.Any, **kwargs: typing.Any) -> object:
            kwargs["ech_config_hook"](ech_config)
            return sock

        resolver.create_connection.side_effect = create_connection
        conn = AsyncHTTPConnection("example.com", resolver=resolver)

        assert await conn._new_conn() is sock
        assert conn._ech_config == ech_config

    @pytest.mark.asyncio
    async def test_async_alt_svc_probe_waits_for_successful_response(self) -> None:
        conn = AsyncHfaceBackend("example.com", disabled_svn={HttpVersion.h3})
        conn.sock = mock.MagicMock()
        conn._svn = HttpVersion.h11
        probe = mock.Mock(side_effect=[None, ("", 443)])
        close_count = 0

        async def close() -> None:
            nonlocal close_count
            close_count += 1

        with mock.patch.object(conn, "_AsyncHfaceBackend__altsvc_probe", probe):
            with mock.patch.object(conn, "close", new=close):
                conn._response = SimpleNamespace(status=401)  # type: ignore[assignment]
                await conn._upgrade()
                conn._response = SimpleNamespace(status=200)  # type: ignore[assignment]
                await conn._upgrade()
                await conn._upgrade()

        assert probe.call_count == 2
        assert conn._svn is HttpVersion.h2
        assert close_count == 1

    @pytest.mark.asyncio
    async def test_async_successful_alt_svc_miss_is_checked_once(self) -> None:
        conn = AsyncHfaceBackend("example.com", disabled_svn={HttpVersion.h3})
        conn.sock = mock.MagicMock()
        conn._svn = HttpVersion.h11
        conn._response = SimpleNamespace(status=200)  # type: ignore[assignment]
        probe = mock.Mock(return_value=None)

        with mock.patch.object(conn, "_AsyncHfaceBackend__altsvc_probe", probe):
            await conn._upgrade()
            await conn._upgrade()

        probe.assert_called_once_with(svc="h2")

    @pytest.mark.parametrize(
        "alt_svc, expected",
        (
            ('h3="foo"', None),
            ('h3="443"', None),
            ('h3="example.com:1:443"', None),
            ('h3="foo", h3=":443"', ("", 443)),
            ('h3="example.com:1:443", h3="example.com:8443"', ("example.com", 8443)),
            ('h3=":443"', ("", 443)),
        ),
    )
    def test_async_alt_svc_probe_skips_malformed_authority(
        self, alt_svc: str, expected: tuple[str, int] | None
    ) -> None:
        conn = AsyncHfaceBackend("example.com")
        conn._response = SimpleNamespace(  # type: ignore[assignment]
            msg=HTTPHeaderDict({"alt-svc": alt_svc})
        )

        assert conn._AsyncHfaceBackend__altsvc_probe(svc="h3") == expected  # type: ignore[attr-defined]
