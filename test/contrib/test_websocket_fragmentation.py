from __future__ import annotations

import pytest

pytest.importorskip("wsproto")
from wsproto.events import (  # noqa: E402
    BytesMessage,
    TextMessage,
)

from test.contrib.websocket_helpers import (
    _build_fragmented_frames,
    _complete_handshake,
    _wire_sync_ext,
)
from urllib3.contrib.webextensions.ws import WebSocketExtensionFromHTTP  # noqa: E402


class TestWebSocketFragmentation:
    """Verify next_payload() correctly reassembles fragmented WebSocket messages."""

    def test_deflate_without_context_takeover(self) -> None:
        from wsproto import ConnectionType
        from wsproto.connection import Connection
        from wsproto.extensions import PerMessageDeflate
        from urllib3.contrib.webextensions.ws import _BoundedDeflate

        deflate = PerMessageDeflate(server_no_context_takeover=True)
        deflate.finalize("permessage-deflate; server_no_context_takeover")
        limit = _BoundedDeflate()
        limit.finalize("permessage-deflate; server_no_context_takeover")
        client = Connection(ConnectionType.CLIENT, extensions=[limit])
        server = Connection(ConnectionType.SERVER, extensions=[deflate])
        for _ in range(2):
            client.receive_data(server.send(BytesMessage(data=b"hello")))
            assert list(client.events()) == [BytesMessage(data=b"hello")]
            assert limit.decoder is None

    def test_fragmented_text_message(self) -> None:
        """A text message split across 3 frames should be fully reassembled."""
        message = "A" * 300
        ext = WebSocketExtensionFromHTTP()
        server = _complete_handshake(ext._protocol)
        frames = _build_fragmented_frames(server, message, chunk_size=100)
        assert len(frames) == 3
        _wire_sync_ext(ext, frames)

        assert ext.next_payload() == message

    def test_fragmented_bytes_message(self) -> None:
        """A binary message split across 4 frames should be fully reassembled."""
        message = b"\x00\xff" * 200  # 400 bytes
        ext = WebSocketExtensionFromHTTP()
        server = _complete_handshake(ext._protocol)
        frames = _build_fragmented_frames(server, message, chunk_size=100)
        assert len(frames) == 4
        _wire_sync_ext(ext, frames)

        assert ext.next_payload() == message

    def test_unfragmented_message(self) -> None:
        """A single-frame message must still be returned correctly."""
        message = "Hello, World!"
        ext = WebSocketExtensionFromHTTP()
        server = _complete_handshake(ext._protocol)
        frames = [server.send(TextMessage(data=message))]
        _wire_sync_ext(ext, frames)

        assert ext.next_payload() == message

    def test_unfragmented_bytearray(self, monkeypatch: pytest.MonkeyPatch) -> None:
        ext = WebSocketExtensionFromHTTP()
        _wire_sync_ext(ext, [])
        event = BytesMessage(bytearray(b"binary"))
        monkeypatch.setattr(ext._protocol, "events", lambda: iter([event]))

        payload = ext.next_payload()
        assert isinstance(payload, bytes)
        assert payload == b"binary"

    def test_sequential_fragmented_messages(self) -> None:
        """Two fragmented messages read via sequential next_payload() calls."""
        msg1 = "First" * 50
        msg2 = "Second" * 50
        ext = WebSocketExtensionFromHTTP()
        server = _complete_handshake(ext._protocol)
        frames = _build_fragmented_frames(
            server, msg1, chunk_size=50
        ) + _build_fragmented_frames(server, msg2, chunk_size=50)
        _wire_sync_ext(ext, frames)

        assert ext.next_payload() == msg1
        assert ext.next_payload() == msg2
