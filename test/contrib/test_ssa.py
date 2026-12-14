from __future__ import annotations

import errno
import os
import select
import socket
import sys
from functools import partial
from typing import Any, Iterator
from unittest.mock import Mock, patch

import pytest

from urllib3._constant import UDP_LINUX_GRO, UDP_LINUX_SEGMENT
from urllib3.contrib.ssa import _gro
from urllib3.util import wait as socket_wait
from urllib3.util.sub_timeout import SubTimeout
from urllib3.util.wait import wait_for_read


if _gro._batch_type is not None:
    from urllib3.contrib.ssa import _recvmmsg

requires_recvmmsg = pytest.mark.skipif(
    _gro._batch_type is None, reason="Linux recvmmsg"
)


@pytest.fixture
def udp_pair() -> Iterator[tuple[socket.socket, socket.socket]]:
    with socket.socket(type=socket.SOCK_DGRAM) as receiver, socket.socket(
        type=socket.SOCK_DGRAM
    ) as sender:
        receiver.bind(("127.0.0.1", 0))
        receiver.settimeout(1)
        sender.connect(receiver.getsockname())
        yield receiver, sender


@pytest.mark.parametrize("packet", [None, b"", b"ready"])
@pytest.mark.parametrize("high_fd", [False, True])
def test_expired_quic_timer_checks_receive_queue(
    packet: bytes | None, high_fd: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    with socket.socket(type=socket.SOCK_DGRAM) as sock, socket.socket(
        type=socket.SOCK_DGRAM
    ) as peer:
        sock.bind(("127.0.0.1", 0))
        sock.settimeout(5)
        if packet is not None:
            peer.sendto(packet, sock.getsockname())
            assert wait_for_read(sock, timeout=5)
        if high_fd:
            monkeypatch.setattr(
                _gro, "select", Mock(select=Mock(side_effect=ValueError))
            )
        callback = Mock()
        sub = SubTimeout(sock, 0.0, callback)
        with sub:
            assert _gro.sync_recv_dgram(sock, 32, gro=False) == packet
        assert sub.timer_fired is (packet is None)
        assert callback.call_count == int(packet is None)
        assert sock.gettimeout() == 5


def test_expired_quic_timer_reports_closed_socket_as_oserror() -> None:
    sock = socket.socket(type=socket.SOCK_DGRAM)
    sock.settimeout(0.0005)
    sock.close()
    with pytest.raises(OSError) as closed:
        _gro.sync_recv_dgram(sock, 32, gro=False)
    assert closed.value.errno == errno.EBADF


@pytest.mark.parametrize("error", [socket.timeout, BlockingIOError, InterruptedError])
def test_quic_burst_does_not_defer_transient_errors(error: type[OSError]) -> None:
    class Receiver(socket.socket):
        calls = 0

        def recv(self, bufsize: int, flags: int = 0) -> bytes:
            self.calls += 1
            if self.calls == 1:
                data = super().recv(bufsize, flags)
                # Readable again, yet the second datagram is gone by the next read.
                sender.send(b"dropped")
                assert wait_for_read(self, timeout=1)
                return data
            raise error()

    with Receiver(type=socket.SOCK_DGRAM) as receiver, socket.socket(
        type=socket.SOCK_DGRAM
    ) as sender:
        receiver.bind(("127.0.0.1", 0))
        receiver.settimeout(1)
        sender.connect(receiver.getsockname())
        reader = _gro.DatagramReadAhead(receiver)
        sender.send(b"first")
        assert (
            _gro.sync_recv_dgram(
                receiver, 65535, gro=False, burst=True, read_ahead=reader
            )
            == b"first"
        )
        assert receiver.calls == 2
        assert not reader


@pytest.mark.parametrize("with_read_ahead", [False, True])
def test_quic_burst_reports_socket_closed_meanwhile_as_oserror(
    with_read_ahead: bool,
) -> None:
    class Receiver(socket.socket):
        def recv(self, bufsize: int, flags: int = 0) -> bytes:
            data = super().recv(bufsize, flags)
            self.close()
            return data

    with socket.socket(type=socket.SOCK_DGRAM) as sender:
        receiver = Receiver(type=socket.SOCK_DGRAM)
        receiver.bind(("127.0.0.1", 0))
        receiver.settimeout(1)
        sender.connect(receiver.getsockname())
        reader = _gro.DatagramReadAhead(receiver) if with_read_ahead else None
        sender.send(b"first")
        read = partial(
            _gro.sync_recv_dgram,
            receiver,
            65535,
            gro=False,
            burst=True,
            read_ahead=reader,
        )
        if reader is not None:
            # What was received is delivered before the error.
            assert read() == b"first"
            assert reader
        with pytest.raises(OSError) as closed:
            read()
        assert closed.value.errno == errno.EBADF
        assert not reader


@pytest.mark.parametrize("timeout", [None, 0.0, 0.01])
def test_quic_read_ahead_defers_socket_errors(
    timeout: float | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_gro, "_batch_type", None)
    monkeypatch.setattr(_gro, "_uses_native_receive", lambda *_: True)
    receiver = Mock(spec=socket.socket)
    receiver.gettimeout.return_value = timeout
    receiver.recv.side_effect = [
        b"first",
        OSError(errno.EMSGSIZE, "pending UDP error"),
        b"second",
        ConnectionRefusedError(),
    ]
    reader = _gro.DatagramReadAhead(receiver)
    read = partial(_gro.sync_recv_dgram, receiver, 65535, gro=False, read_ahead=reader)
    assert read(burst=True) == [b"first", b"second"]
    receiver.settimeout.assert_called_with(timeout)
    with pytest.raises(ConnectionRefusedError):
        read()


def test_quic_burst_ends_when_readiness_cannot_be_checked(
    udp_pair: tuple[socket.socket, socket.socket], monkeypatch: pytest.MonkeyPatch
) -> None:
    receiver, sender = udp_pair
    reader = _gro.DatagramReadAhead(receiver)
    sender.send(b"first")
    # select() cannot watch a descriptor above FD_SETSIZE.
    monkeypatch.setattr(_gro, "_uses_native_receive", lambda *_: False)
    monkeypatch.setattr(socket_wait, "wait_for_socket", None)
    monkeypatch.setattr(_gro, "wait_for_read", Mock(side_effect=ValueError))
    assert (
        _gro.sync_recv_dgram(receiver, 65535, gro=False, burst=True, read_ahead=reader)
        == b"first"
    )
    assert not reader


def test_short_quic_timer_respects_user_timeout() -> None:
    with socket.socket(type=socket.SOCK_DGRAM) as sock, patch(
        "time.time", return_value=0.0
    ), patch.object(select, "select", return_value=([], [], [])) as wait:
        sock.settimeout(1)
        callback = Mock()
        sub = SubTimeout(sock, 0.0005, callback)
        with sub:
            _gro.sync_recv_dgram(sock, 32, gro=False)
        wait.assert_called_once_with((sock,), (), (), 0.0005)
        callback.assert_called_once_with()
        assert sock.gettimeout() == 1

        sock.settimeout(0.0001)
        sub = SubTimeout(sock, 0.0005, callback)
        with pytest.raises(socket.timeout), sub:
            _gro.sync_recv_dgram(sock, 32, gro=False)
        wait.assert_called_with((sock,), (), (), sock.gettimeout())
        callback.assert_called_once_with()
        assert not sub.timer_fired


@pytest.mark.skipif(sys.platform != "linux", reason="Linux UDP path MTU errors")
@pytest.mark.parametrize("gro", [False, True])
@pytest.mark.parametrize("with_read_ahead", [False, True])
@pytest.mark.parametrize(
    "failure_at,code",
    [
        (1, errno.EMSGSIZE),
        (2, errno.EMSGSIZE),
        (1, errno.ECONNREFUSED),
        (2, errno.ECONNREFUSED),
    ],
)
def test_quic_receive_handles_pending_socket_error(
    gro: bool,
    with_read_ahead: bool,
    failure_at: int,
    code: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    method = "recvmsg" if gro else "recv"
    receive = getattr(socket.socket, method)
    reads = 0

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver, socket.socket(
        socket.AF_INET, socket.SOCK_DGRAM
    ) as sender:

        def read(sock: socket.socket, *args: Any) -> Any:
            nonlocal reads
            if sock is receiver:
                reads += 1
                if reads == failure_at:
                    raise OSError(code, "pending UDP error")
            return receive(sock, *args)

        monkeypatch.setattr(socket.socket, method, read)
        receiver.bind(("127.0.0.1", 0))
        receiver.settimeout(1)
        for packet in (b"first", b"second"):
            sender.sendto(packet, receiver.getsockname())
        reader = _gro.DatagramReadAhead(receiver) if with_read_ahead else None
        if code == errno.ECONNREFUSED and (failure_at == 1 or reader is None):
            with pytest.raises(ConnectionRefusedError):
                _gro.sync_recv_dgram(
                    receiver, 65535, gro=gro, burst=True, read_ahead=reader
                )
            return
        data = _gro.sync_recv_dgram(
            receiver, 65535, gro=gro, burst=True, read_ahead=reader
        )
        if failure_at == 1:
            assert data == [b"first", b"second"]
        else:
            assert data == b"first"
            if code == errno.ECONNREFUSED:
                with pytest.raises(ConnectionRefusedError):
                    _gro.sync_recv_dgram(receiver, 65535, gro=gro, read_ahead=reader)
            assert (
                _gro.sync_recv_dgram(receiver, 65535, gro=gro, read_ahead=reader)
                == b"second"
            )
        assert receiver.gettimeout() == 1


def test_quic_receive_size_errors_share_one_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = iter([0.0, 0.25, 1.0])
    monkeypatch.setattr(_gro, "monotonic", lambda: next(clock))
    timeouts = []

    def receive(sock: socket.socket, size: int) -> bytes:
        timeouts.append(sock.gettimeout())
        raise OSError(errno.EMSGSIZE, "pending UDP error")

    monkeypatch.setattr(socket.socket, "recv", receive)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(1)
        with pytest.raises(socket.timeout):
            _gro.sync_recv_dgram(sock, 1500, gro=False)
        assert timeouts == [1.0, 0.75]
        assert sock.gettimeout() == 1.0


@pytest.mark.parametrize("timeout", [None, 0.0, 0.01])
@pytest.mark.parametrize("family", [socket.AF_INET, socket.AF_INET6])
def test_quic_receive_batch_keeps_order_and_socket_mode(
    timeout: float | None, family: socket.AddressFamily
) -> None:
    if family == socket.AF_INET6 and not socket.has_ipv6:
        pytest.skip("IPv6 unavailable")
    with socket.socket(family, socket.SOCK_DGRAM) as receiver, socket.socket(
        family, socket.SOCK_DGRAM
    ) as sender:
        try:
            receiver.bind(("::1" if family == socket.AF_INET6 else "127.0.0.1", 0))
        except OSError as exc:
            if family == socket.AF_INET6 and exc.errno == errno.EADDRNOTAVAIL:
                pytest.skip("IPv6 loopback unavailable")
            raise
        sender.connect(receiver.getsockname())
        receiver.settimeout(timeout)
        packets = [bytes([i]) if i != 2 else b"" for i in range(72)]
        for packet in packets:
            sender.send(packet)
        actual: list[bytes] = []
        reader = _gro.DatagramReadAhead(receiver)
        while len(actual) < len(packets):
            assert reader.pending or wait_for_read(receiver, timeout=1)
            group = _gro.sync_recv_dgram(
                receiver, 65535, gro=False, burst=True, read_ahead=reader
            )
            actual.extend(group if isinstance(group, list) else [group])
            assert receiver.gettimeout() == timeout
            if os.name == "posix":
                assert os.get_blocking(receiver.fileno()) == (timeout is None)
        assert actual == packets


@pytest.mark.parametrize("replace_socket", [False, True])
def test_quic_receive_respects_socket_recv_override(
    replace_socket: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    class WrappedSocket(socket.socket):
        buffered = b"ready"

        def recv(self, bufsize: int, flags: int = 0) -> bytes:
            if self.buffered:
                packet, self.buffered = self.buffered, b""
                return packet
            return super().recv(bufsize, flags).upper()

    with WrappedSocket(type=socket.SOCK_DGRAM) as receiver, socket.socket(
        type=socket.SOCK_DGRAM
    ) as sender:
        if replace_socket:
            monkeypatch.setattr(socket, "socket", WrappedSocket)
        receiver.bind(("127.0.0.1", 0))
        receiver.settimeout(0.00005)
        read = partial(
            _gro.sync_recv_dgram,
            receiver,
            65535,
            gro=False,
            read_ahead=_gro.DatagramReadAhead(receiver),
        )
        assert read() == b"ready"
        for data in (b"one", b"two"):
            sender.sendto(data, receiver.getsockname())
        assert read(burst=True) == [b"ONE", b"TWO"]


@requires_recvmmsg
def test_quic_receive_batch_skips_unix_datagrams() -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        assert (
            _gro.DatagramReadAhead(sock).recv_into(sock, [b"first"], 65535, False)
            is False
        )


@requires_recvmmsg
@pytest.mark.parametrize("gro_first", [False, True])
def test_quic_receive_batch_with_packet_info_and_read_ahead(
    udp_pair: tuple[socket.socket, socket.socket], gro_first: bool
) -> None:
    from urllib3._constant import UDP_MAX_RECV_BURST

    receiver, sender = udp_pair
    try:
        receiver.setsockopt(_gro._SOL_UDP, UDP_LINUX_GRO, 1)
        receiver.setsockopt(socket.IPPROTO_IP, getattr(socket, "IP_PKTINFO", 8), 1)
    except OSError:
        pytest.skip("Linux UDP GRO and packet info required")
    expected = []
    if not gro_first:
        sender.send(b"first")
        expected.append(b"first")
    for group in range(8):
        packets = [bytes([group, i]) * 16 for i in range(33 if group < 4 else 31)]
        packets[-1] = packets[-1][:-1]  # The last GRO segment may be shorter.
        sender.sendmsg(
            [b"".join(packets)],
            [(_gro._SOL_UDP, UDP_LINUX_SEGMENT, _gro._UINT16.pack(32))],
        )
        expected.extend(packets)
    reader = _gro.DatagramReadAhead(receiver)
    read = partial(_gro.sync_recv_dgram, receiver, 65535, gro=True, read_ahead=reader)
    with patch.object(_recvmmsg, "_recvmmsg", wraps=_recvmmsg._recvmmsg) as syscall:
        block = read(burst=True)
    assert block == expected[:UDP_MAX_RECV_BURST]
    if not gro_first:
        syscall.assert_called_once()
        assert reader.pending
        assert not wait_for_read(receiver, timeout=0)
    sender.send(b"last")
    expected.append(b"last")
    actual = list(block)
    while len(actual) < len(expected):
        block = read(burst=bool(len(actual) % 2))
        if isinstance(block, list):
            assert len(block) <= UDP_MAX_RECV_BURST
            actual.extend(block)
        else:
            actual.append(block)
    assert actual == expected
    assert not reader.pending


@requires_recvmmsg
def test_quic_receive_batch_ancillary_bounds() -> None:
    buffers = _recvmmsg.DatagramBatch(65535)
    header = _recvmmsg._CMSG
    records = [(socket.SOL_SOCKET, 1, b"x"), (_gro._SOL_UDP, UDP_LINUX_GRO, b"abcd")]
    data = b"".join(
        (header.pack(socket.CMSG_LEN(len(value)), level, kind) + value).ljust(
            socket.CMSG_SPACE(len(value)), b"\0"
        )
        for level, kind, value in records
    )
    buffers.control[1].raw = data
    assert buffers.ancillary(1, len(data)) == records
    assert buffers.ancillary(1, socket.CMSG_SPACE(1) + header.size) == records[:1]
    assert buffers.ancillary(0, len(buffers.control[0]) + len(data)) == []


@requires_recvmmsg
def test_quic_receive_batch_rejects_mismatched_cmsg_layout() -> None:
    import runpy

    with patch.object(socket, "CMSG_LEN", return_value=_recvmmsg._CMSG.size + 1):
        with pytest.raises(ImportError, match="control message header"):
            runpy.run_path(_recvmmsg.__file__)


@requires_recvmmsg
def test_quic_receive_batch_rejects_length_outside_slot() -> None:
    buffers = _recvmmsg.DatagramBatch(65535)

    def report_length(*args: Any) -> int:
        buffers.slots[0].length = buffers.size + 1
        return 1

    with socket.socket(type=socket.SOCK_DGRAM) as sock, patch.object(
        _recvmmsg, "_recvmmsg", report_length
    ), pytest.raises(OSError) as exc:
        buffers.recv_into(sock, [b"first"], False)
    assert exc.value.errno == errno.EIO


@requires_recvmmsg
def test_quic_receive_batch_descriptor_lifetime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dup = os.dup
    with socket.socket(type=socket.SOCK_DGRAM) as sock:
        duplicates = []

        def close_after_dup(fd: int) -> int:
            pinned = dup(fd)
            duplicates.append(pinned)
            sock.close()
            return pinned

        monkeypatch.setattr(os, "dup", close_after_dup)
        with patch.object(_recvmmsg, "_recvmmsg") as receive, pytest.raises(
            OSError
        ) as exc:
            _gro.DatagramReadAhead(sock).recv_into(sock, [b"first"], 65535, True)
        assert exc.value.errno == errno.EBADF
        receive.assert_not_called()
        assert len(duplicates) == 1
        with pytest.raises(OSError) as exc:
            os.fstat(duplicates[0])
        assert exc.value.errno == errno.EBADF


@requires_recvmmsg
def test_quic_receive_batch_dup_failure() -> None:
    with socket.socket(type=socket.SOCK_DGRAM) as sock, patch.object(
        os, "dup", side_effect=OSError(errno.EMFILE, "dup")
    ):
        assert not _gro.DatagramReadAhead(sock).recv_into(
            sock, [b"first"], 65535, False
        )


@requires_recvmmsg
@pytest.mark.parametrize(
    "code",
    [
        errno.ENOSYS,
        errno.EPERM,
        errno.EACCES,
        errno.EMSGSIZE,
        errno.EINTR,
        errno.EAGAIN,
        errno.ECONNREFUSED,
    ],
)
def test_quic_receive_batch_socket_errors(
    udp_pair: tuple[socket.socket, socket.socket],
    code: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ctypes

    def fail(fd: int, *args: Any) -> int:
        ctypes.set_errno(errno.EBADF if fd == -1 and code == errno.EACCES else code)
        return -1

    monkeypatch.setattr(_recvmmsg, "_recvmmsg", fail)
    receiver, sender = udp_pair
    sender.send(b"first")
    sender.send(b"second")
    receive = partial(
        _gro.sync_recv_dgram,
        receiver,
        65535,
        gro=True,
        burst=True,
        read_ahead=_gro.DatagramReadAhead(receiver),
    )
    if code in (errno.ENOSYS, errno.EPERM):
        assert receive() == [b"first", b"second"]
    else:
        assert receive() == b"first"
        if code in (errno.ECONNREFUSED, errno.EACCES):
            with pytest.raises(OSError) as exc:
                receive()
            assert exc.value.errno == code
        assert receive() == b"second"


@requires_recvmmsg
@pytest.mark.parametrize("failure", [MemoryError, PermissionError])
def test_quic_receive_batch_allocation_failure(
    udp_pair: tuple[socket.socket, socket.socket], failure: type[Exception]
) -> None:
    receiver, sender = udp_pair
    read = partial(
        _gro.sync_recv_dgram,
        receiver,
        65535,
        gro=True,
        burst=True,
        read_ahead=_gro.DatagramReadAhead(receiver),
    )
    with patch.object(_recvmmsg, "_madvise", side_effect=failure) as allocate:
        sender.send(b"alone")
        assert read() == b"alone"
        allocate.assert_not_called()
        for _ in range(2):
            sender.send(b"first")
            sender.send(b"second")
            assert read() == [b"first", b"second"]
        allocate.assert_called_once()


@requires_recvmmsg
def test_quic_receive_batch_reuses_small_reads_and_releases_large_reads(
    udp_pair: tuple[socket.socket, socket.socket],
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    receiver, sender = udp_pair
    reader = _gro.DatagramReadAhead(receiver)

    def receive(size: int, packet: bytes) -> None:
        sender.send(b"first")
        sender.send(packet)
        assert _gro.sync_recv_dgram(
            receiver, size, gro=False, burst=True, read_ahead=reader
        ) == [b"first", packet]

    receive(65535, b"small")
    (first,) = reader._idle
    with ThreadPoolExecutor(1) as worker:
        worker.submit(receive, 65535, b"small").result()
    assert reader._idle == [first]
    receive(262144, b"small")
    (second,) = reader._idle
    assert first.payload.closed
    assert len(second.payload) <= 2 * 1024 * 1024
    # A single large UDP datagram can touch most of a slot.
    receive(262144, b"x" * 65000)
    assert second.touched == 0
    assert reader._idle == [second]
    assert not second.payload.closed
    receive(262144, b"small")
    assert reader._idle == [second]


@requires_recvmmsg
def test_quic_receive_batch_is_discarded_when_pages_cannot_be_released(
    udp_pair: tuple[socket.socket, socket.socket],
) -> None:
    import mmap

    receiver, sender = udp_pair
    reader = _gro.DatagramReadAhead(receiver)
    packets = [b"first", b"second"]
    for packet in packets:
        sender.send(packet)
    native_madvise = _recvmmsg._madvise
    refused: list[int] = []

    def refuse_release(payload: Any, option: int, *args: int) -> None:
        if option != _recvmmsg._DONTNEED:
            return native_madvise(payload, option, *args)
        refused.append(option)
        raise OSError(errno.ENOMEM, "injected")

    # Every datagram counts as a large read, whatever the page size is.
    with patch.object(mmap, "PAGESIZE", 1), patch.object(
        _recvmmsg, "_madvise", refuse_release
    ):
        assert (
            _gro.sync_recv_dgram(
                receiver, 65535, gro=False, burst=True, read_ahead=reader
            )
            == packets
        )
    assert len(refused) == 1
    assert not reader._idle


def test_gro_unpack_keeps_empty_datagram_with_control_flags() -> None:
    assert _gro._unpack_gro(b"", [], _gro._MSG_CTRUNC or 8, 65535) == b""


@requires_recvmmsg
@pytest.mark.parametrize("during_receive", [False, True])
def test_quic_connection_close_releases_batch(during_receive: bool) -> None:
    from urllib3.backend.hface import HfaceBackend

    with socket.socket(type=socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        conn = HfaceBackend("localhost")
        conn.sock = sock
        conn._dgram_read_ahead = reader = _gro.DatagramReadAhead(sock)
        assert reader.recv_into(sock, [b"first"], 65535, False)
        (batch,) = reader._idle

        if during_receive:
            receive = _recvmmsg._recvmmsg

            def close_while_reading(*args: Any) -> int:
                conn.close()
                assert not batch.payload.closed
                return int(receive(*args))

            with patch.object(_recvmmsg, "_recvmmsg", close_while_reading):
                assert reader.recv_into(sock, [b"first"], 65535, False)
        else:
            conn.close()

        assert batch.payload.closed
        assert not reader._idle
        assert conn._dgram_read_ahead is None


@requires_recvmmsg
def test_quic_receive_batch_delivers_data_before_later_socket_error(
    udp_pair: tuple[socket.socket, socket.socket],
) -> None:
    import ctypes

    native_recv = _recvmmsg._recvmmsg
    receiver, sender = udp_pair
    reader = _gro.DatagramReadAhead(receiver)
    packets = [bytes([i]) for i in range(9)]
    for packet in packets:
        sender.send(packet)

    def fail_on_second_read(*args: Any) -> int:
        if wait_for_read(receiver, timeout=0):
            return int(native_recv(*args))
        ctypes.set_errno(errno.ECONNREFUSED)
        return -1

    with patch.object(_recvmmsg, "_recvmmsg", fail_on_second_read):
        assert (
            _gro.sync_recv_dgram(
                receiver, 262144, gro=False, burst=True, read_ahead=reader
            )
            == packets
        )
        assert reader
        with pytest.raises(ConnectionRefusedError):
            _gro.sync_recv_dgram(receiver, 262144, gro=False, read_ahead=reader)
        assert not reader


@requires_recvmmsg
def test_quic_receive_batch_concurrent_readers() -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    ready = Barrier(4, timeout=5)

    def transfer(tag: int) -> None:
        with socket.socket(type=socket.SOCK_DGRAM) as receiver, socket.socket(
            type=socket.SOCK_DGRAM
        ) as sender:
            receiver.settimeout(2)
            receiver.bind(("127.0.0.1", 0))
            sender.connect(receiver.getsockname())
            reader = _gro.DatagramReadAhead(receiver)
            for turn in range(8):
                packets = [bytes([tag, turn, i]) * 400 for i in range(16)]
                for packet in packets:
                    sender.send(packet)
                ready.wait()
                assert (
                    _gro.sync_recv_dgram(
                        receiver, 65535, gro=True, burst=True, read_ahead=reader
                    )
                    == packets
                )

    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(transfer, range(4)))


@pytest.mark.skipif(sys.platform != "win32", reason="Winsock UDP truncation")
def test_quic_receive_skips_truncated_windows_datagram() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver, socket.socket(
        socket.AF_INET, socket.SOCK_DGRAM
    ) as sender:
        receiver.bind(("127.0.0.1", 0))
        receiver.settimeout(1)
        sender.connect(receiver.getsockname())
        sender.send(b"oversized")
        sender.send(b"next")
        assert _gro.sync_recv_dgram(receiver, 4, gro=False) == b"next"


def test_sync_datagram_send_propagates_connection_error() -> None:
    failure = ConnectionRefusedError(errno.ECONNREFUSED, "injected send failure")

    class Sender(socket.socket):
        fail_send = True

        def send(self, data: Any, *args: Any, **kwargs: Any) -> int:
            if self.fail_send:
                raise failure
            return super().send(data, *args, **kwargs)

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver, Sender(
        socket.AF_INET, socket.SOCK_DGRAM
    ) as sender:
        receiver.bind(("127.0.0.1", 0))
        receiver.settimeout(5)
        sender.connect(receiver.getsockname())
        with pytest.raises(ConnectionRefusedError) as caught:
            _gro.sync_send_dgram(sender, b"failed")
        assert caught.value is failure
        sender.fail_send = False
        _gro.sync_send_dgram(sender, b"after")
        assert receiver.recv(1024) == b"after"


@pytest.mark.skipif(not hasattr(socket.socket, "sendmsg"), reason="POSIX sendmsg")
@pytest.mark.parametrize("grouped", [False, True])
@pytest.mark.parametrize("failure", [errno.EMSGSIZE, errno.ECONNREFUSED])
def test_sync_gso_send_failure_preserves_datagrams(grouped: bool, failure: int) -> None:
    class Sender(socket.socket):
        failed = False

        def sendmsg(self, buffers: Any, *args: Any, **kwargs: Any) -> int:
            # Force the batch fallback while individual sends remain real UDP.
            raise OSError(errno.EMSGSIZE, "injected rejected batch")

        def send(self, data: Any, *args: Any, **kwargs: Any) -> int:
            if not self.failed:
                self.failed = True
                raise OSError(failure, "injected datagram failure")
            return super().send(data, *args, **kwargs)

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver, Sender(
        socket.AF_INET, socket.SOCK_DGRAM
    ) as sender:
        receiver.bind(("127.0.0.1", 0))
        receiver.settimeout(5)
        sender.connect(receiver.getsockname())
        messages = [b"one", b"two"] if grouped else [b"one"]
        if failure == errno.ECONNREFUSED:
            with pytest.raises(ConnectionRefusedError):
                _gro.sync_sendmsg_gso(sender, messages)
        else:
            _gro.sync_sendmsg_gso(sender, messages)
            if grouped:
                assert receiver.recv(1024) == b"two"
        _gro.sync_sendmsg_gso(sender, [])
        _gro.sync_sendmsg_gso(sender, [b"after"])
        assert receiver.recv(1024) == b"after"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux UDP GRO metadata")
@pytest.mark.parametrize("mode", ["truncated", "ancillary-truncated", "single"])
@pytest.mark.usefixtures("python_udp_transport")
def test_kernel_gro_receive_boundaries(
    mode: str,
) -> None:
    class Receiver(socket.socket):
        saw_control = False

        def recvmsg(
            self, bufsize: int, ancbufsize: int = 0, *args: Any, **kwargs: Any
        ) -> Any:
            data, ancillary, flags, address = super().recvmsg(
                1 if mode == "truncated" else bufsize,
                0 if mode == "ancillary-truncated" else ancbufsize,
                *args,
                **kwargs,
            )
            self.saw_control = bool(ancillary or flags)
            return data, ancillary, flags, address

    with Receiver(socket.AF_INET, socket.SOCK_DGRAM) as receiver, socket.socket(
        socket.AF_INET, socket.SOCK_DGRAM
    ) as sender:
        try:
            receiver.setsockopt(_gro._SOL_UDP, UDP_LINUX_GRO, 1)
            sender.setsockopt(_gro._SOL_UDP, UDP_LINUX_SEGMENT, 0)
        except OSError:
            pytest.skip("Kernel does not support UDP segmentation offload")
        receiver.bind(("127.0.0.1", 0))
        sender.connect(receiver.getsockname())
        payload = b"segment"
        # Two segments force ancillary truncation when recvmsg is given no
        # ancillary buffer space. A single segment may have no GRO metadata.
        packet = payload * (2 if mode == "ancillary-truncated" else 1)
        receiver.settimeout(5)
        sender.sendmsg(
            [packet],
            [
                (
                    _gro._SOL_UDP,
                    UDP_LINUX_SEGMENT,
                    _gro._UINT16.pack(len(payload)),
                )
            ],
        )
        if mode == "truncated":
            with pytest.raises(OSError, match="payload truncated"):
                _gro.sync_recv_gro(receiver, 1024)
        else:
            assert _gro.sync_recv_gro(receiver, 1024) == packet
        if mode != "single":
            assert receiver.saw_control, "Kernel did not deliver truncation flags"


@pytest.mark.skipif(not hasattr(socket.socket, "sendmsg"), reason="POSIX sendmsg")
def test_sync_gso_empty_datagram_is_delivered() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender, socket.socket(
        socket.AF_INET, socket.SOCK_DGRAM
    ) as receiver:
        receiver.bind(("127.0.0.1", 0))
        receiver.settimeout(5)
        sender.connect(receiver.getsockname())
        _gro.sync_sendmsg_gso(sender, [b""])
        assert receiver.recv(1) == b""
