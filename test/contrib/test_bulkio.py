from __future__ import annotations

import socket
import ssl
import threading
import time
import typing
from contextlib import contextmanager

import pytest
import trustme

from urllib3 import PoolManager
from urllib3.contrib.anytls import IS_NONSTDLIB
from urllib3.contrib.bulkio import RECV_MAX, TLS_SOCKET_TYPE, met_ahead, recv_tls

pytestmark = pytest.mark.skipif(
    IS_NONSTDLIB, reason="recv_tls only concerns the stdlib ssl backend"
)

RECORD = 16384
PAYLOAD = bytes(range(256)) * (64 * RECORD // 256)
RESPONSE = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(PAYLOAD)


@pytest.fixture(scope="module")
def ca() -> trustme.CA:
    return trustme.CA()


@contextmanager
def pouring_server(ca: trustme.CA, *, http: bool = False) -> typing.Iterator[int]:
    """A TLS peer that sends PAYLOAD at once, then closes after hearing from us."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert("localhost").configure_cert(context)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)

    def serve() -> None:
        try:
            raw, _ = listener.accept()
            with context.wrap_socket(raw, server_side=True) as peer:
                peer.settimeout(10)
                if http:
                    while b"\r\n\r\n" not in peer.recv(65536):
                        pass
                    peer.sendall(RESPONSE)
                peer.sendall(PAYLOAD)
                peer.recv(1)
                peer.unwrap()
        except OSError:
            pass

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()

    try:
        yield listener.getsockname()[1]
    finally:
        listener.close()
        thread.join(10)


def connect(ca: trustme.CA, port: int, timeout: float | None) -> ssl.SSLSocket:
    context = ssl.create_default_context()
    ca.configure_trust(context)
    sock = socket.create_connection(("127.0.0.1", port))
    sock.settimeout(timeout)
    tls = context.wrap_socket(sock, server_hostname="localhost")
    assert tls.__class__ is TLS_SOCKET_TYPE
    # let the peer's payload reach our kernel.
    time.sleep(0.3)
    return tls


def drain(tls: ssl.SSLSocket, first: bytes) -> bytes:
    data = bytearray(first)
    while len(data) < len(PAYLOAD):
        chunk = recv_tls(tls, 8 * RECORD)
        assert chunk, "Peer closed before the full payload"
        data.extend(chunk)
    return bytes(data)


class ScriptedSocket:
    """Just enough of a socket to observe what recv_tls does to it."""

    def __init__(
        self, timeout: float | None, script: list[bytes | BaseException]
    ) -> None:
        self.timeout = timeout
        self.script = script
        self.timeouts_seen: list[float | None] = []

    def gettimeout(self) -> float | None:
        return self.timeout

    def settimeout(self, value: float | None) -> None:
        self.timeout = value

    def pending(self) -> int:
        return 0

    def recv(self, bufsize: int) -> bytes:
        self.timeouts_seen.append(self.timeout)
        step = self.script.pop(0)
        if isinstance(step, BaseException):
            raise step
        assert len(step) <= bufsize
        return step


def scripted(
    timeout: float | None, *script: bytes | BaseException
) -> tuple[ScriptedSocket, typing.Any]:
    sock = ScriptedSocket(timeout, list(script))
    return sock, sock


@pytest.mark.parametrize("timeout", [None, 5])
def test_spans_records_and_restores_the_timeout(
    ca: trustme.CA, timeout: float | None
) -> None:
    with pouring_server(ca) as port, connect(ca, port, timeout) as tls:
        first = recv_tls(tls, 8 * RECORD)
        assert len(first) == 8 * RECORD
        assert tls.gettimeout() == timeout
        assert drain(tls, first) == PAYLOAD


def test_never_returns_more_than_asked(ca: trustme.CA) -> None:
    with pouring_server(ca) as port, connect(ca, port, 5) as tls:
        # not enough room for a second record, then room for exactly two.
        first = recv_tls(tls, RECORD + 1)
        assert len(first) == RECORD
        first += recv_tls(tls, 2 * RECORD + 1)
        assert len(first) == 3 * RECORD
        assert drain(tls, first) == PAYLOAD


def test_nonblocking_socket_is_read_once() -> None:
    full = b"r" * RECORD
    observed, sock = scripted(0, full)
    assert recv_tls(sock, 8 * RECORD) == full
    assert observed.timeouts_seen == [0]


def test_end_of_stream_is_reported_after_the_data(ca: trustme.CA) -> None:
    with pouring_server(ca) as port, connect(ca, port, 5) as tls:
        assert drain(tls, b"") == PAYLOAD
        tls.sendall(b"!")
        assert recv_tls(tls, 8 * RECORD) == b""
        assert recv_tls(tls, 8 * RECORD) == b""


@pytest.mark.parametrize("timeout", [None, 5])
def test_further_reads_never_wait(timeout: float | None) -> None:
    full = b"r" * RECORD
    observed, sock = scripted(timeout, full, full, ssl.SSLWantReadError())

    assert recv_tls(sock, 8 * RECORD) == full * 2
    # the first read waits as configured, the others cannot.
    assert observed.timeouts_seen == [timeout, 0, 0]
    assert observed.timeout == timeout


def test_a_short_record_does_not_trigger_further_reads() -> None:
    observed, sock = scripted(5, b"r" * (RECORD - 1))

    assert len(recv_tls(sock, 8 * RECORD)) == RECORD - 1
    assert observed.timeouts_seen == [5]


def test_amount_is_capped() -> None:
    full = b"r" * RECORD
    observed, sock = scripted(5, *[full] * (RECV_MAX // RECORD + 4))

    assert len(recv_tls(sock, 4 * RECV_MAX)) == RECV_MAX


def test_error_is_raised_after_the_bytes_that_preceded_it() -> None:
    full = b"r" * RECORD
    observed, sock = scripted(5, full, full, ConnectionResetError(), full)

    assert recv_tls(sock, 8 * RECORD) == full * 2
    assert observed.timeout == 5

    with pytest.raises(ConnectionResetError):
        recv_tls(sock, 8 * RECORD)

    # it is reported once, then reads go on as the socket allows.
    assert recv_tls(sock, RECORD) == full


def test_closed_socket_preserves_data_and_deferred_read_error() -> None:
    class ClosedDuringRead(ScriptedSocket):
        def settimeout(self, value: float | None) -> None:
            if not self.script:
                raise OSError("socket is closed")
            super().settimeout(value)

    full = b"r" * RECORD
    reset = ConnectionResetError("connection reset during read-ahead")
    sock = typing.cast(ssl.SSLSocket, ClosedDuringRead(5, [full, reset]))

    assert recv_tls(sock, 2 * RECORD) == full
    with pytest.raises(ConnectionResetError) as caught:
        recv_tls(sock, RECORD)
    assert caught.value is reset


def test_end_of_stream_met_ahead_is_reported_to_those_who_ask() -> None:
    full = b"r" * RECORD
    observed, sock = scripted(5, full, full, b"", b"")

    assert not met_ahead(sock)
    assert recv_tls(sock, 8 * RECORD) == full * 2
    # the kernel has nothing left to announce it.
    assert met_ahead(sock)
    assert recv_tls(sock, 8 * RECORD) == b""
    assert met_ahead(sock)
    # and the socket still answers for itself.
    assert observed.pending() == 0


def test_error_met_ahead_is_reported_until_raised() -> None:
    full = b"r" * RECORD
    observed, sock = scripted(5, full, ssl.SSLError("bad record"), full)

    assert recv_tls(sock, 8 * RECORD) == full
    assert met_ahead(sock)

    with pytest.raises(ssl.SSLError, match="bad record"):
        recv_tls(sock, 8 * RECORD)

    assert not met_ahead(sock)
    assert observed.pending() == 0


def test_nothing_met_ahead_is_nothing_to_report() -> None:
    full = b"r" * RECORD
    observed, sock = scripted(5, full, full, ssl.SSLWantReadError())

    assert recv_tls(sock, 8 * RECORD) == full * 2
    assert not met_ahead(sock)


def test_met_ahead_accepts_any_socket() -> None:
    with socket.socket() as plain:
        assert not met_ahead(plain)

    assert not met_ahead(object())


def test_pending_keeps_its_meaning_at_end_of_stream(ca: trustme.CA) -> None:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert("localhost").configure_cert(context)
    listener = socket.socket()
    listener.settimeout(10)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    body = PAYLOAD[: 4 * RECORD]
    done = threading.Event()

    def serve() -> None:
        try:
            raw, _ = listener.accept()
            with context.wrap_socket(raw, server_side=True) as peer:
                peer.sendall(body)
                # goodbye at the TLS level, the TCP connection stays open.
                peer.settimeout(0.05)
                try:
                    peer.unwrap()
                except OSError:
                    pass
                done.wait(10)
        except OSError:
            pass

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()

    try:
        with connect(ca, listener.getsockname()[1], 5) as tls:
            assert recv_tls(tls, 8 * RECORD) == body
            assert met_ahead(tls)
            # no decrypted byte is waiting, and the socket says so.
            assert tls.pending() == 0
            assert ssl.SSLSocket.pending(tls) == 0
            assert tls.recv(1) == b""
            assert recv_tls(tls, 8 * RECORD) == b""
    finally:
        done.set()
        thread.join(10)
        listener.close()


def test_timeout_is_restored_whatever_happens() -> None:
    full = b"r" * RECORD
    observed, sock = scripted(5, full, KeyboardInterrupt())

    with pytest.raises(KeyboardInterrupt):
        recv_tls(sock, 8 * RECORD)

    assert observed.timeout == 5


def test_backend_reads_tls_in_bulk_and_leaves_the_context_alone(
    ca: trustme.CA, monkeypatch: pytest.MonkeyPatch
) -> None:
    theirs = ssl.create_default_context()
    ca.configure_trust(theirs)
    sizes: list[int] = []

    def observed_recv_tls(sock: ssl.SSLSocket, bufsize: int) -> bytes:
        data = recv_tls(sock, bufsize)
        sizes.append(len(data))
        return data

    monkeypatch.setattr("urllib3.backend.hface.recv_tls", observed_recv_tls)

    with pouring_server(ca, http=True) as port:
        with PoolManager(ssl_context=theirs, timeout=5, retries=False) as pm:
            response = pm.request(
                "GET", f"https://localhost:{port}/", preload_content=False
            )
            assert response.status == 200
            # let the peer's payload reach our kernel.
            time.sleep(0.3)
            assert b"".join(response.stream(8 * RECORD)) == PAYLOAD
            response.release_conn()

    assert max(sizes) > RECORD
    assert theirs.sslsocket_class is ssl.SSLSocket


def test_pool_does_not_reuse_a_connection_whose_goodbye_was_read_ahead(
    ca: trustme.CA,
) -> None:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert("localhost").configure_cert(context)
    listener = socket.socket()
    listener.settimeout(10)
    listener.bind(("127.0.0.1", 0))
    listener.listen(2)
    body = PAYLOAD[: 4 * RECORD]
    head = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body)
    connections: list[ssl.SSLSocket] = []

    def answer() -> ssl.SSLSocket:
        raw, _ = listener.accept()
        peer = context.wrap_socket(raw, server_side=True)
        connections.append(peer)
        peer.settimeout(10)
        while b"\r\n\r\n" not in peer.recv(65536):
            pass
        peer.sendall(head)
        peer.sendall(body)
        return peer

    def serve() -> None:
        try:
            first = answer()
            # say goodbye at the TLS level, but keep the TCP connection open:
            # nothing remains in our peer's kernel to give that away.
            first.settimeout(0.05)
            try:
                first.unwrap()
            except OSError:
                pass
            answer()
        except OSError:
            pass

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()

    theirs = ssl.create_default_context()
    ca.configure_trust(theirs)
    url = f"https://localhost:{listener.getsockname()[1]}/"

    try:
        with PoolManager(ssl_context=theirs, timeout=3, retries=False) as pm:
            for _ in range(2):
                response = pm.request("GET", url, preload_content=False)
                # let the body, and the goodbye behind it, reach our kernel.
                time.sleep(0.3)
                assert b"".join(response.stream(8 * RECORD)) == body
                response.release_conn()
    finally:
        thread.join(10)
        for peer in connections:
            peer.close()
        listener.close()

    assert len(connections) == 2
