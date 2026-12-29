from __future__ import annotations

import socket
import sys
import typing
from types import SimpleNamespace
from unittest import mock

import pytest

from urllib3._collections import HTTPHeaderDict
from urllib3.backend import HttpVersion
from urllib3.backend.hface import HfaceBackend
from urllib3.connection import (  # type: ignore[attr-defined]
    CertificateError,
    HTTPConnection,
    HTTPSConnection,
    _match_hostname,
    _url_from_connection,
    _wrap_proxy_error,
)
from urllib3.contrib.ssa._gro import DatagramReadAhead
from urllib3.contrib.hface import HTTP1Protocol, HTTP2Protocol, HTTPProtocolFactory
from urllib3.contrib.hface.protocols.http1._h11 import HTTP1ProtocolHyperImpl
from urllib3.contrib.hface.protocols.http2._h2 import HTTP2ProtocolHyperImpl
from urllib3.exceptions import HTTPError, ProxyError, ResponseNotReady, SSLError
from urllib3.util import ssl_
from urllib3.util.ssl_match_hostname import (
    CertificateError as ImplementationCertificateError,
)
from urllib3.util.ssl_match_hostname import _dnsname_match, match_hostname

if typing.TYPE_CHECKING:
    from urllib3._typing import _TYPE_PEER_CERT_RET_DICT


@pytest.mark.parametrize("implementation", ["h11", "H11", "h2", "H2"])
def test_protocol_factory_explicit_implementation(implementation: str) -> None:
    protocol_type = HTTP1Protocol if implementation.lower() == "h11" else HTTP2Protocol
    default = HTTPProtocolFactory.new(protocol_type)
    explicit = HTTPProtocolFactory.new(protocol_type, implementation=implementation)
    assert type(explicit) is type(default)
    assert explicit is not default


def test_protocol_factory_missing_implementation() -> None:
    with pytest.raises(NotImplementedError, match="cannot be loaded") as exc:
        HTTPProtocolFactory.new(HTTP1Protocol, implementation="not_installed")  # type: ignore[type-abstract]
    assert isinstance(exc.value.__cause__, ImportError)


def test_http2_flow_control_after_peer_reset() -> None:
    protocol = HTTP2ProtocolHyperImpl()
    protocol.submit_headers(
        1,
        [
            (b":method", b"GET"),
            (b":scheme", b"https"),
            (b":authority", b"localhost"),
            (b":path", b"/"),
        ],
    )
    # RST_STREAM(CANCEL) on stream 1.
    protocol.bytes_received(bytes.fromhex("000004 03 00 00000001 00000008"))
    assert protocol.has_pending_event(stream_id=1)
    with pytest.raises(protocol.exceptions()):
        protocol.should_wait_remote_flow_control(1, 1)
    assert not protocol.has_pending_event(stream_id=1)


@pytest.mark.skipif(
    sys.implementation.name == "pypy", reason="Known PyPy memoryview limitations"
)
@pytest.mark.parametrize("http2", [False, True], ids=["http1", "http2"])
@pytest.mark.parametrize("strided", [False, True], ids=["typed", "strided"])
def test_submit_view_counts_wire_bytes(http2: bool, strided: bool) -> None:
    data = memoryview(b"a0b0c0d0")[::2] if strided else memoryview(b"abcd").cast("H")
    expected = data.tobytes()
    protocol = HTTP2ProtocolHyperImpl() if http2 else HTTP1ProtocolHyperImpl()
    stream_id = protocol.get_available_stream_id()
    protocol.submit_headers(
        stream_id,
        [
            (b":method", b"POST"),
            (b":scheme", b"https"),
            (b":authority", b"localhost"),
            (b":path", b"/"),
            (b"content-length", str(len(expected)).encode()),
        ],
    )
    protocol.bytes_to_send()
    if isinstance(protocol, HTTP2ProtocolHyperImpl):
        window = protocol._connection.local_flow_control_window(stream_id)
    protocol.submit_data(stream_id, data, end_stream=True)
    wire = protocol.bytes_to_send()
    if isinstance(protocol, HTTP2ProtocolHyperImpl):
        assert window - protocol._connection.local_flow_control_window(
            stream_id
        ) == len(expected)
        assert wire[:9] == len(expected).to_bytes(
            3, "big"
        ) + b"\x00\x01" + stream_id.to_bytes(4, "big")
        wire = wire[9:]
    assert wire == expected


@pytest.mark.skipif(
    sys.implementation.name == "pypy", reason="Known PyPy memoryview limitations"
)
@pytest.mark.parametrize("legacy", [False, True], ids=["strided", "legacy"])
def test_http3_submit_view(legacy: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("qh3")
    from urllib3.contrib.hface._configuration import QuicTLSConfig
    from urllib3.contrib.hface.protocols.http3 import _qh3

    if legacy:
        monkeypatch.setattr(_qh3, "_QH3_REQUIRES_BYTES", True)
    protocol = _qh3.HTTP3ProtocolAioQuicImpl(
        server_name="localhost",
        remote_address=("127.0.0.1", 443),
        tls_config=QuicTLSConfig(insecure=True),
    )
    protocol.bytes_to_send()
    stream_id = protocol.get_available_stream_id()
    protocol.submit_headers(
        stream_id,
        [
            (b":method", b"POST"),
            (b":scheme", b"https"),
            (b":authority", b"localhost"),
            (b":path", b"/"),
        ],
    )
    assert protocol._http is not None
    send_data = mock.Mock(wraps=protocol._http.send_data)
    monkeypatch.setattr(protocol._http, "send_data", send_data)
    data = memoryview(b"abcd") if legacy else memoryview(b"a0b0c0d0")[::2]
    protocol.submit_data(stream_id, data, end_stream=True)
    send_data.assert_called_once_with(stream_id, b"abcd", True)
    if legacy:
        assert isinstance(send_data.call_args[0][1], bytes)


class TestConnection:
    """
    Tests in this suite should not make any network requests or connections.
    """

    def test_unix_peer_is_not_an_ip_destination(self) -> None:
        conn = HTTPConnection("localhost")
        sock = mock.Mock(spec=socket.socket, type=socket.SOCK_STREAM)
        sock.getpeername.return_value = "/tmp/app.sock"
        conn.sock = sock
        conn._post_conn()
        assert conn.conn_info is not None
        assert conn.conn_info.destination_address is None

    def test_idle_quic_connection_drains_read_ahead_before_polling(self) -> None:
        conn = HfaceBackend("localhost")
        protocol = mock.Mock()
        protocol.expect_pong.return_value = False
        protocol.bytes_to_send.return_value = b""
        conn._svn = HttpVersion.h3
        conn._protocol = protocol
        with socket.socket(type=socket.SOCK_DGRAM) as sock:
            conn.sock = sock
            conn._dgram_read_ahead = DatagramReadAhead(sock)
            conn._dgram_read_ahead.pending.extend([b"one", b"two"])
            sock.settimeout(1)
            with mock.patch(
                "urllib3.backend.hface.wait_for_read", return_value=False
            ) as wait:
                assert conn.peek_and_react()
                wait.assert_not_called()
                protocol.many_bytes_received.assert_called_once_with([b"one", b"two"])
                assert not conn.peek_and_react()
                wait.assert_called_once_with(sock, timeout=0)
            assert sock.gettimeout() == 1
            conn.close()
            assert conn._dgram_read_ahead is None

    def test_putheader_preserves_multiple_values(self) -> None:
        conn = HTTPConnection("localhost")
        conn.sock = mock.MagicMock()
        conn._protocol = HTTP1ProtocolHyperImpl()
        conn._svn = HttpVersion.h11
        conn.putrequest("GET", "/")
        conn.putheader("x-item", "first", "second")
        conn.endheaders()
        wire = conn.sock.sendall.call_args[0][0]
        assert b"x-item: first\r\nx-item: second\r\n" in wire.lower()

    def test_new_conn_receives_ech_config(self) -> None:
        ech_config = b"ech-config"
        sock = mock.MagicMock(type=socket.SOCK_STREAM)
        resolver = mock.MagicMock()

        def create_connection(*args: typing.Any, **kwargs: typing.Any) -> object:
            kwargs["ech_config_hook"](ech_config)
            return sock

        resolver.create_connection.side_effect = create_connection
        conn = HTTPConnection("example.com", resolver=resolver)

        assert conn._new_conn() is sock
        assert conn._ech_config == ech_config

    def test_alt_svc_probe_waits_for_successful_response(self) -> None:
        conn = HfaceBackend("example.com", disabled_svn={HttpVersion.h3})
        conn.sock = mock.MagicMock()
        conn._svn = HttpVersion.h11
        probe = mock.Mock(side_effect=[None, ("", 443)])

        with mock.patch.object(conn, "_HfaceBackend__altsvc_probe", probe):
            with mock.patch.object(conn, "close") as close:
                conn._response = SimpleNamespace(status=401)  # type: ignore[assignment]
                conn._upgrade()
                conn._response = SimpleNamespace(status=200)  # type: ignore[assignment]
                conn._upgrade()
                conn._upgrade()

        assert probe.call_count == 2
        assert conn._svn is HttpVersion.h2
        close.assert_called_once()

    @pytest.mark.parametrize("status", (302, 401, 503))
    def test_alt_svc_on_unsuccessful_response_is_honored(self, status: int) -> None:
        conn = HfaceBackend("example.com", disabled_svn={HttpVersion.h3})
        conn.sock = mock.MagicMock()
        conn._svn = HttpVersion.h11
        probe = mock.Mock(return_value=("", 443))

        with mock.patch.object(conn, "_HfaceBackend__altsvc_probe", probe):
            with mock.patch.object(conn, "close") as close:
                conn._response = SimpleNamespace(status=status)  # type: ignore[assignment]
                conn._upgrade()

        probe.assert_called_once_with(svc="h2")
        assert conn._svn is HttpVersion.h2
        close.assert_called_once()

    def test_successful_alt_svc_miss_is_checked_once(self) -> None:
        conn = HfaceBackend("example.com", disabled_svn={HttpVersion.h3})
        conn.sock = mock.MagicMock()
        conn._svn = HttpVersion.h11
        conn._response = SimpleNamespace(status=200)  # type: ignore[assignment]
        probe = mock.Mock(return_value=None)

        with mock.patch.object(conn, "_HfaceBackend__altsvc_probe", probe):
            conn._upgrade()
            conn._upgrade()

        probe.assert_called_once_with(svc="h2")

    def test_alt_svc_does_not_probe_disabled_protocols(self) -> None:
        conn = HfaceBackend(
            "example.com", disabled_svn={HttpVersion.h2, HttpVersion.h3}
        )
        conn.sock = mock.MagicMock()
        conn._svn = HttpVersion.h11
        conn._response = SimpleNamespace(status=200)  # type: ignore[assignment]

        with mock.patch.object(conn, "_HfaceBackend__altsvc_probe") as probe:
            conn._upgrade()
            conn._upgrade()

        probe.assert_not_called()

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
    def test_alt_svc_probe_skips_malformed_authority(
        self, alt_svc: str, expected: tuple[str, int] | None
    ) -> None:
        conn = HfaceBackend("example.com")
        conn._response = SimpleNamespace(  # type: ignore[assignment]
            msg=HTTPHeaderDict({"alt-svc": alt_svc})
        )

        assert conn._HfaceBackend__altsvc_probe(svc="h3") == expected  # type: ignore[attr-defined]

    def test_match_hostname_no_cert(self) -> None:
        cert = None
        asserted_hostname = "foo"
        with pytest.raises(ValueError):
            _match_hostname(cert, asserted_hostname)

    def test_match_hostname_empty_cert(self) -> None:
        cert: _TYPE_PEER_CERT_RET_DICT = {}
        asserted_hostname = "foo"
        with pytest.raises(ValueError):
            _match_hostname(cert, asserted_hostname)

    def test_match_hostname_match(self) -> None:
        cert: _TYPE_PEER_CERT_RET_DICT = {"subjectAltName": (("DNS", "foo"),)}
        asserted_hostname = "foo"
        _match_hostname(cert, asserted_hostname)

    def test_match_hostname_mismatch(self) -> None:
        cert: _TYPE_PEER_CERT_RET_DICT = {"subjectAltName": (("DNS", "foo"),)}
        asserted_hostname = "bar"
        try:
            with mock.patch("urllib3.connection.log.warning") as mock_log:
                _match_hostname(cert, asserted_hostname)
        except CertificateError as e:
            assert "hostname 'bar' doesn't match 'foo'" in str(e)
            mock_log.assert_called_once_with(
                "Certificate did not match expected hostname: %s. Certificate: %s",
                "bar",
                {"subjectAltName": (("DNS", "foo"),)},
            )
            assert e._peer_cert == cert  # type: ignore[attr-defined]

    def test_match_hostname_no_dns(self) -> None:
        cert: _TYPE_PEER_CERT_RET_DICT = {"subjectAltName": (("DNS", ""),)}
        asserted_hostname = "bar"
        try:
            with mock.patch("urllib3.connection.log.warning") as mock_log:
                _match_hostname(cert, asserted_hostname)
        except CertificateError as e:
            assert "hostname 'bar' doesn't match ''" in str(e)
            mock_log.assert_called_once_with(
                "Certificate did not match expected hostname: %s. Certificate: %s",
                "bar",
                {"subjectAltName": (("DNS", ""),)},
            )
            assert e._peer_cert == cert  # type: ignore[attr-defined]

    def test_match_hostname_startwith_wildcard(self) -> None:
        cert: _TYPE_PEER_CERT_RET_DICT = {"subjectAltName": (("DNS", "*"),)}
        asserted_hostname = "foo"
        _match_hostname(cert, asserted_hostname)

    def test_match_hostname_dnsname(self) -> None:
        cert: _TYPE_PEER_CERT_RET_DICT = {
            "subjectAltName": (("DNS", "xn--p1b6ci4b4b3a*.xn--11b5bs8d"),)
        }
        asserted_hostname = "xn--p1b6ci4b4b3a*.xn--11b5bs8d"
        _match_hostname(cert, asserted_hostname)

    def test_match_hostname_include_wildcard(self) -> None:
        cert: _TYPE_PEER_CERT_RET_DICT = {"subjectAltName": (("DNS", "foo*"),)}
        asserted_hostname = "foobar"
        _match_hostname(cert, asserted_hostname)

    def test_match_hostname_more_than_one_dnsname_error(self) -> None:
        cert: _TYPE_PEER_CERT_RET_DICT = {
            "subjectAltName": (("DNS", "foo*"), ("DNS", "fo*"))
        }
        asserted_hostname = "bar"
        with pytest.raises(CertificateError, match="doesn't match either of"):
            _match_hostname(cert, asserted_hostname)

    def test_dnsname_match_include_more_than_one_wildcard_error(self) -> None:
        with pytest.raises(CertificateError, match="too many wildcards in certificate"):
            _dnsname_match("foo**", "foobar")

    def test_match_hostname_ignore_common_name(self) -> None:
        cert: _TYPE_PEER_CERT_RET_DICT = {"subject": ((("commonName", "foo"),),)}
        asserted_hostname = "foo"
        with pytest.raises(
            ImplementationCertificateError,
            match="no appropriate subjectAltName fields were found",
        ):
            match_hostname(cert, asserted_hostname)

    def test_match_hostname_check_common_name(self) -> None:
        cert: _TYPE_PEER_CERT_RET_DICT = {"subject": ((("commonName", "foo"),),)}
        asserted_hostname = "foo"
        match_hostname(cert, asserted_hostname, True)

    def test_match_hostname_ip_address(self) -> None:
        cert: _TYPE_PEER_CERT_RET_DICT = {
            "subjectAltName": (("IP Address", "1.1.1.1"),)
        }
        asserted_hostname = "1.1.1.2"
        try:
            with mock.patch("urllib3.connection.log.warning") as mock_log:
                _match_hostname(cert, asserted_hostname)
        except CertificateError as e:
            assert "hostname '1.1.1.2' doesn't match '1.1.1.1'" in str(e)
            mock_log.assert_called_once_with(
                "Certificate did not match expected hostname: %s. Certificate: %s",
                "1.1.1.2",
                {"subjectAltName": (("IP Address", "1.1.1.1"),)},
            )
            assert e._peer_cert == cert  # type: ignore[attr-defined]

    @pytest.mark.parametrize(
        ["asserted_hostname", "san_ip"],
        [
            ("1:2::3:4", "1:2:0:0:0:0:3:4"),
            ("1:2:0:0::3:4", "1:2:0:0:0:0:3:4"),
            ("::0.1.0.2", "0:0:0:0:0:0:1:2"),
            ("::1%42", "0:0:0:0:0:0:0:1"),
            ("::2%iface", "0:0:0:0:0:0:0:2"),
        ],
    )
    def test_match_hostname_ip_address_ipv6(
        self, asserted_hostname: str, san_ip: str
    ) -> None:
        """Check that hostname matches follow RFC 9110 rules for IPv6."""
        cert: _TYPE_PEER_CERT_RET_DICT = {"subjectAltName": (("IP Address", san_ip),)}
        match_hostname(cert, asserted_hostname)

    def test_match_hostname_ip_address_ipv6_doesnt_match(self) -> None:
        cert: _TYPE_PEER_CERT_RET_DICT = {
            "subjectAltName": (("IP Address", "1:2::2:1"),)
        }
        asserted_hostname = "1:2::2:2"
        try:
            with mock.patch("urllib3.connection.log.warning") as mock_log:
                _match_hostname(cert, asserted_hostname)
        except CertificateError as e:
            assert "hostname '1:2::2:2' doesn't match '1:2::2:1'" in str(e)
            mock_log.assert_called_once_with(
                "Certificate did not match expected hostname: %s. Certificate: %s",
                "1:2::2:2",
                {"subjectAltName": (("IP Address", "1:2::2:1"),)},
            )
            assert e._peer_cert == cert  # type: ignore[attr-defined]

    def test_match_hostname_dns_with_brackets_doesnt_match(self) -> None:
        cert: _TYPE_PEER_CERT_RET_DICT = {
            "subjectAltName": (
                ("DNS", "localhost"),
                ("IP Address", "localhost"),
            )
        }
        asserted_hostname = "[localhost]"
        with pytest.raises(CertificateError) as e:
            _match_hostname(cert, asserted_hostname)
        assert (
            "hostname '[localhost]' doesn't match either of 'localhost', 'localhost'"
            in str(e.value)
        )

    def test_match_hostname_ip_address_ipv6_brackets(self) -> None:
        cert: _TYPE_PEER_CERT_RET_DICT = {
            "subjectAltName": (("IP Address", "1:2::2:1"),)
        }
        asserted_hostname = "[1:2::2:1]"
        # Assert no error is raised
        _match_hostname(cert, asserted_hostname)

    def test_HTTPSConnection_default_socket_options(self) -> None:
        conn = HTTPSConnection("not.a.real.host", port=443)
        assert conn.socket_options == [
            (socket.IPPROTO_TCP, socket.TCP_NODELAY, 1, "tcp")
        ]

    @pytest.mark.parametrize(
        "proxy_scheme, err_part",
        [
            ("http", "Unable to connect to proxy"),
            (
                "https",
                "Unable to connect to proxy. Your proxy appears to only use HTTP and not HTTPS",
            ),
        ],
    )
    def test_wrap_proxy_error(self, proxy_scheme: str, err_part: str) -> None:
        new_err = _wrap_proxy_error(HTTPError("unknown protocol"), proxy_scheme)
        assert isinstance(new_err, ProxyError) is True
        assert err_part in new_err.args[0]

    def test_url_from_pool(self) -> None:
        conn = HTTPConnection("google.com", port=80)

        path = "path?query=foo"
        assert f"http://google.com:80/{path}" == _url_from_connection(conn, path)

    def test_getresponse_requires_reponseoptions(self) -> None:
        conn = HTTPConnection("google.com", port=80)

        # Should error if a request has not been sent
        with pytest.raises(ResponseNotReady):
            conn.getresponse()

    def test_assert_fingerprint_closes_socket(self) -> None:
        context = mock.create_autospec(ssl_.SSLContext)
        context.wrap_socket.return_value.getpeercert.return_value = b"fake cert"
        conn = HTTPSConnection(
            "google.com",
            port=443,
            assert_fingerprint="AA:AA:AA:AA:AA:AA:AA:AA:AA:AA:AA:AA:AA:AA:AA:AA:AA:AA:AA:AA",
            ssl_context=context,
        )
        with mock.patch.object(conn, "_new_conn"):
            with pytest.raises(SSLError):
                conn.connect()

        context.wrap_socket.return_value.close.assert_called_once_with()

    def test_assert_hostname_closes_socket(self) -> None:
        context = mock.create_autospec(ssl_.SSLContext)
        context.wrap_socket.return_value.getpeercert.return_value = {
            "subjectAltName": (("DNS", "google.com"),)
        }
        context.wrap_socket.return_value.context = context
        conn = HTTPSConnection(
            "google.com", port=443, assert_hostname="example.com", ssl_context=context
        )
        with mock.patch.object(conn, "_new_conn"):
            with pytest.raises(ImplementationCertificateError):
                conn.connect()

        context.wrap_socket.return_value.close.assert_called_once_with()


def test_socket_state_ignores_pending_mtu_error_only_on_udp() -> None:
    import errno

    from urllib3.util.socket_state import is_established

    sock = mock.Mock(spec=socket.socket, type=socket.SOCK_DGRAM)
    sock.getsockopt.side_effect = [errno.EMSGSIZE, errno.ECONNREFUSED, errno.EMSGSIZE]
    assert is_established(sock)
    assert not is_established(sock)
    sock.type = socket.SOCK_STREAM
    assert not is_established(sock)


def test_socket_state_detects_refused_connection() -> None:
    import errno

    from urllib3.util.socket_state import is_established
    from urllib3.util.wait import wait_for_write

    with socket.socket() as destination, socket.socket() as client:
        destination.bind(("127.0.0.1", 0))
        address = destination.getsockname()
        # A bound, non-listening socket can silently drop SYNs on macOS/Windows.
        destination.close()
        client.setblocking(False)
        result = client.connect_ex(address)
        assert result != 0
        if result in (errno.EINPROGRESS, errno.EWOULDBLOCK, 10035):
            assert wait_for_write(client, 5)
        assert not is_established(client)


def test_socket_state_handles_close_after_descriptor_check() -> None:
    from urllib3.util.socket_state import is_established

    class ClosingSocket(socket.socket):
        def fileno(self) -> int:
            descriptor = super().fileno()
            self.close()
            return descriptor

    with ClosingSocket() as sock:
        assert not is_established(sock)
