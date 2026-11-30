from __future__ import annotations

from unittest.mock import Mock

import pytest

from urllib3.backend._async.hface import AsyncHfaceBackend
from urllib3.backend.hface import HfaceBackend
from urllib3.contrib.hface._stream_matrix import StreamMatrix
from urllib3.contrib.hface.events import (
    ConnectionTerminated,
    DataReceived,
    EarlyHeadersReceived,
    HandshakeCompleted,
    HeadersReceived,
)
from urllib3.contrib.hface.protocols.http2._h2 import HTTP2ProtocolHyperImpl


def test_discard_stream_preserves_other_streams_and_global_events() -> None:
    sm = StreamMatrix()
    handshake = HandshakeCompleted("h2")
    other = HeadersReceived(3, (), True)
    goaway = ConnectionTerminated()
    sm.extend([handshake, DataReceived(1, b"body", False), other, goaway])
    sm.append(DataReceived(1, b"tail", True))
    sm.discard(1)
    sm.discard(1)
    sm.discard(99)
    assert sm.count() == 3
    assert sm.stream_count == 1
    assert sm.streams == [3]
    assert sm.count(1) == 0
    assert sm.popleft(3) is handshake
    assert sm.popleft(3) is other
    assert sm.popleft() is goaway
    assert not sm


def test_global_event_count_tracks_consumption() -> None:
    sm = StreamMatrix()
    assert sm.count(stream_id=-1) == 0
    sm.append(HandshakeCompleted("h2"))
    assert sm.has()
    assert not sm.has(ignore_connection_events=True)
    sm.append(HeadersReceived(1, (), True))
    assert sm.has(ignore_connection_events=True)
    sm.append(ConnectionTerminated())
    assert sm.count(stream_id=-1) == 2
    assert sm.count(stream_id=1) == 1
    assert isinstance(sm.popleft(stream_id=1), HandshakeCompleted)
    assert sm.count(stream_id=-1) == 1
    assert isinstance(sm.popleft(stream_id=1), HeadersReceived)
    assert sm.count(stream_id=-1) == 1
    assert sm.has()
    assert not sm.has(ignore_connection_events=True)
    assert isinstance(sm.popleft(), ConnectionTerminated)
    assert sm.count(stream_id=-1) == 0
    assert not sm


def test_single_ev_in_matrix() -> None:
    sm = StreamMatrix()

    assert sm.count() == 0

    sm.append(HandshakeCompleted("h2"))

    assert sm.count() == 1

    sm.append(HeadersReceived(headers=(), stream_id=1, end_stream=True))

    assert sm.count() == 2
    assert sm.count(stream_id=0) == 0
    assert sm.count(stream_id=1) == 1

    assert isinstance(sm.popleft(), HandshakeCompleted)


def test_flat_stream_matrix() -> None:
    sm = StreamMatrix()

    assert bool(sm) is False

    sm.append(HandshakeCompleted("h2"))
    sm.append(HeadersReceived(4, (), True))
    sm.append(HeadersReceived(7, (), False))
    sm.append(DataReceived(7, b"foo", False))
    sm.append(DataReceived(7, b"", True))
    sm.append(ConnectionTerminated())

    assert bool(sm) is True
    assert len(sm) == 6

    assert isinstance(sm.popleft(), HandshakeCompleted)
    cursor_ev = sm.popleft()

    assert isinstance(cursor_ev, HeadersReceived)
    assert cursor_ev.stream_id == 4

    cursor_ev = sm.popleft()
    assert isinstance(cursor_ev, HeadersReceived)
    assert cursor_ev.stream_id == 7

    cursor_ev = sm.popleft()
    assert isinstance(cursor_ev, DataReceived)
    assert cursor_ev.stream_id == 7
    assert cursor_ev.data == b"foo"

    cursor_ev = sm.popleft()
    assert isinstance(cursor_ev, DataReceived)
    assert cursor_ev.stream_id == 7
    assert cursor_ev.data == b""

    assert isinstance(sm.popleft(), ConnectionTerminated)


def test_non_flat_stream_matrix() -> None:
    sm = StreamMatrix()

    sm.append(HandshakeCompleted("h2"))
    sm.append(HeadersReceived(4, (), True))
    sm.append(HeadersReceived(7, (), False))
    sm.append(DataReceived(7, b"foo", False))
    sm.append(DataReceived(7, b"", True))
    sm.append(ConnectionTerminated())

    assert isinstance(sm.popleft(stream_id=4), HandshakeCompleted)
    cursor_ev = sm.popleft(stream_id=7)

    assert isinstance(cursor_ev, HeadersReceived)
    assert cursor_ev.stream_id == 7

    cursor_ev = sm.popleft(stream_id=7)
    assert isinstance(cursor_ev, DataReceived)
    assert cursor_ev.stream_id == 7
    assert cursor_ev.data == b"foo"

    cursor_ev = sm.popleft(stream_id=7)
    assert isinstance(cursor_ev, DataReceived)
    assert cursor_ev.stream_id == 7
    assert cursor_ev.data == b""

    cursor_ev = sm.popleft()

    assert isinstance(cursor_ev, HeadersReceived)
    assert cursor_ev.stream_id == 4

    assert isinstance(sm.popleft(), ConnectionTerminated)

    assert sm.popleft(stream_id=7) is None


def test_extend_matrix_stream() -> None:
    sm = StreamMatrix()

    sm.extend(
        [
            HandshakeCompleted("h2"),
        ]
    )

    assert sm.streams == []

    sm.extend(
        [
            HeadersReceived(4, (), True),
        ]
    )

    assert sm.streams == [4]

    sm.extend(
        [
            HeadersReceived(7, (), False),
            DataReceived(7, b"foo", False),
            DataReceived(7, b"", True),
            ConnectionTerminated(),
        ]
    )

    assert sm.streams == [4, 7]

    assert sm.count() == 6

    assert isinstance(sm.popleft(stream_id=4), HandshakeCompleted)
    cursor_ev = sm.popleft(stream_id=7)

    assert isinstance(cursor_ev, HeadersReceived)
    assert cursor_ev.stream_id == 7

    cursor_ev = sm.popleft(stream_id=7)
    assert isinstance(cursor_ev, DataReceived)
    assert cursor_ev.stream_id == 7
    assert cursor_ev.data == b"foo"

    cursor_ev = sm.popleft(stream_id=7)
    assert isinstance(cursor_ev, DataReceived)
    assert cursor_ev.stream_id == 7
    assert cursor_ev.data == b""

    cursor_ev = sm.popleft()

    assert isinstance(cursor_ev, HeadersReceived)
    assert cursor_ev.stream_id == 4

    assert isinstance(sm.popleft(), ConnectionTerminated)


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize(
    "last, limit, respect_fin",
    [
        pytest.param(DataReceived(1, b"x", True), 4, True, id="data-fin"),
        pytest.param(DataReceived(1, b"x"), 4, True, id="short-read"),
        pytest.param(DataReceived(1, b"x"), 1, True, id="size-reached"),
        pytest.param(HeadersReceived(1, [], True), None, True, id="trailers-fin"),
        pytest.param(
            HeadersReceived(1, [], True), None, False, id="unbounded-trailers"
        ),
        pytest.param(None, 4, True, id="yield-to-ready-stream"),
    ],
)
async def test_body_exchange_preserves_deferred_events(
    asynchronous: bool,
    last: DataReceived | HeadersReceived | None,
    limit: int | None,
    respect_fin: bool,
) -> None:
    protocol = HTTP2ProtocolHyperImpl()
    hints = [
        EarlyHeadersReceived(1, [(b":status", status)]) for status in (b"100", b"103")
    ]
    sibling = DataReceived(3, b"other", True)
    expected = [last] if last is not None else []
    protocol.reshelve(*hints, *expected, sibling)

    # All events are already queued. A socket read would block a live stream.
    sock = Mock()
    sock.recv.side_effect = AssertionError("Unexpected socket read")
    backend: HfaceBackend | AsyncHfaceBackend
    if asynchronous:
        backend = AsyncHfaceBackend("localhost")
        exchange = getattr(backend, "_AsyncHfaceBackend__exchange_until")
    else:
        backend = HfaceBackend("localhost")
        exchange = getattr(backend, "_HfaceBackend__exchange_until")
    backend.sock = sock
    backend._protocol = protocol
    result = exchange(
        DataReceived,
        stream_id=1,
        event_type_collectable=(DataReceived, HeadersReceived),
        maximal_data_in_read=limit,
        data_in_len_from=lambda event: len(event.data),
        respect_end_stream_signal=respect_fin,
        yield_to_other=True,
    )
    events = await result if asynchronous else result
    assert events == expected
    assert list(protocol.events(stream_id=1)) == hints
    assert list(protocol.events(stream_id=3)) == [sibling]
