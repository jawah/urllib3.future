from __future__ import annotations

import gc
import socket
import typing
from unittest import mock
from unittest.mock import MagicMock, patch

import pytest

from test import requires_network, resolvesLocalhostFQDN
from urllib3 import ConnectionInfo, HttpVersion, connection_from_url
from urllib3._constant import DEFAULT_BLOCKSIZE
from urllib3.backend.hface import _HAS_HTTP3_SUPPORT as _SYNC_HAS_HTTP3_SUPPORT
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.contrib.webextensions import (
    FastWebSocketExtensionFromHTTP,
    WebSocketExtensionFromHTTP,
)
from urllib3.exceptions import LocationValueError
from urllib3.poolmanager import (
    PoolKey,
    PoolManager,
    ProxyManager,
    _default_key_normalizer,
    key_fn_by_scheme,
)
from urllib3.response import HTTPResponse
from urllib3.util import retry, timeout
from urllib3.util.url import Url


class TestPoolManager:
    @pytest.mark.parametrize("scheme", ["ws", "wss"])
    @pytest.mark.parametrize("disabled_svn", [(), (HttpVersion.h3,)])
    @pytest.mark.parametrize("override", [False, True])
    @pytest.mark.parametrize("http_first", [False, True])
    def test_extension_protocol_restrictions_are_local(
        self,
        scheme: str,
        disabled_svn: tuple[HttpVersion, ...],
        override: bool,
        http_first: bool,
    ) -> None:
        if (
            WebSocketExtensionFromHTTP is None
            and FastWebSocketExtensionFromHTTP is None
        ):
            pytest.skip("test requires a WebSocket backend")
        caller_options = set(disabled_svn)
        manager_options = {HttpVersion.h11} if override else caller_options
        expected_options = manager_options.copy()
        pool_kwargs = {"disabled_svn": caller_options} if override else None
        http_scheme = "https" if scheme == "wss" else "http"
        url = f"{http_scheme}://example.test/"

        with PoolManager(disabled_svn=manager_options) as manager:
            existing = manager.connection_from_url(url) if http_first else None
            websocket = manager.connection_from_url(
                f"{scheme}://example.test/", pool_kwargs=pool_kwargs
            )
            assert caller_options == set(disabled_svn)
            assert manager.connection_pool_kw["disabled_svn"] == expected_options
            assert websocket.conn_kw["disabled_svn"] == set(disabled_svn) | {
                HttpVersion.h2,
                HttpVersion.h3,
            }
            normal = manager.connection_from_url(url)
            assert normal is not websocket
            assert normal.conn_kw["disabled_svn"] == expected_options
            if existing is not None:
                assert normal is existing
                assert existing.conn_kw["disabled_svn"] == expected_options
            assert manager.connection_from_url(url) is normal
            assert (
                manager.connection_from_url(
                    f"{scheme}://example.test/", pool_kwargs=pool_kwargs
                )
                is websocket
            )
            other = manager.connection_from_url(f"{http_scheme}://other.test/")
            assert other.conn_kw["disabled_svn"] == expected_options
            assert manager.pools.rsize() == 3

    @pytest.mark.parametrize("scheme", ["http", "https"])
    @pytest.mark.parametrize("proxy_host", [None, "proxy", "[fe80::2%25251]"])
    @pytest.mark.parametrize("zone", ["251", "25ethA"])
    def test_scoped_ipv6_request_pool(
        self, scheme: str, proxy_host: str | None, zone: str
    ) -> None:
        manager = (
            ProxyManager(f"http://{proxy_host}:8080") if proxy_host else PoolManager()
        )
        with manager:
            with patch.object(
                HTTPConnectionPool,
                "urlopen",
                autospec=True,
                return_value=HTTPResponse(status=200),
            ) as request:
                response = manager.urlopen("GET", f"{scheme}://[fe80::1%25{zone}]/")
            assert response.status == 200
            pool = request.call_args[0][0]
            if proxy_host and scheme == "http":
                assert pool.host == (
                    "proxy" if proxy_host == "proxy" else "fe80::2%251"
                )
            else:
                assert pool.host == f"fe80::1%{zone}"
                assert pool._tunnel_host == f"[fe80::1%{zone}]"

    @pytest.mark.parametrize("scheme", ["http", "https", "ws", "wss"])
    @pytest.mark.parametrize("from_url", [False, True])
    @pytest.mark.parametrize(
        "zone, other_zone",
        [("ethA", "etha"), ("251", "1"), ("25ethA", "ethA"), ("25251", "251")],
    )
    def test_scoped_ipv6_pool_key_preserves_zone_case(
        self, scheme: str, from_url: bool, zone: str, other_zone: str
    ) -> None:
        if (
            scheme in ("ws", "wss")
            and WebSocketExtensionFromHTTP is None
            and FastWebSocketExtensionFromHTTP is None
        ):
            pytest.skip("test requires a WebSocket backend")
        with PoolManager() as manager:
            pools = []
            for host in (f"FE80::1%{zone}", f"fe80::1%{other_zone}", f"fe80::1%{zone}"):
                if from_url:
                    url = f"{scheme}://[{host.replace('%', '%25')}]:8080/"
                    pools.append(manager.connection_from_url(url))
                else:
                    pools.append(manager.connection_from_host(host, 8080, scheme))
            assert pools[0] is not pools[1]
            assert pools[0] is pools[2]
            assert pools[0].host == f"fe80::1%{zone}"
            assert pools[1].host == f"fe80::1%{other_zone}"

    @resolvesLocalhostFQDN()
    def test_same_url(self) -> None:
        # Convince ourselves that normally we don't get the same object
        conn1 = connection_from_url("http://localhost:8081/foo")
        conn2 = connection_from_url("http://localhost:8081/bar")

        assert conn1 != conn2

        # Now try again using the PoolManager
        p = PoolManager(1)

        conn1 = p.connection_from_url("http://localhost:8081/foo")

        assert (
            repr(p)
            == '<PoolManager <HTTPConnectionPool "localhost:8081" (Closed)> <TrafficPolice 1/1 (Idle)>>'
        )

        conn2 = p.connection_from_url("http://localhost:8081/bar")

        assert (
            repr(p)
            == '<PoolManager <HTTPConnectionPool "localhost:8081" (Closed)> <TrafficPolice 1/1 (Idle)>>'
        )

        assert conn1 == conn2

        # Ensure that FQDNs are handled separately from relative domains
        p = PoolManager(2)

        assert repr(p) == "<PoolManager <TrafficPolice 0/2 (Idle)>>"

        conn1 = p.connection_from_url("http://localhost.:8081/foo")
        conn2 = p.connection_from_url("http://localhost:8081/bar")

        assert (
            repr(p)
            == '<PoolManager <HTTPConnectionPool "localhost.:8081" (Closed)>; <HTTPConnectionPool "localhost:8081" (Closed)> <TrafficPolice 2/2 (Idle)>>'
        )

        assert conn1 != conn2

    def test_many_urls(self) -> None:
        urls = [
            "http://localhost:8081/foo",
            "http://www.google.com/mail",
            "http://localhost:8081/bar",
            "https://www.google.com/",
            "https://www.google.com/mail",
            "http://yahoo.com",
            "http://bing.com",
            "http://yahoo.com/",
        ]

        connections = set()

        p = PoolManager(10)

        for url in urls:
            conn = p.connection_from_url(url)
            connections.add(conn)

        assert len(connections) == 5

    def test_full_manager(self) -> None:
        urls = [
            "http://yahoo.com",
            "http://bing.com",
            "http://yahoo.co.jp/",
        ]

        p = PoolManager(2)

        for url in urls:
            p.connection_from_url(url)

        assert len([e for e in p.pools._map if isinstance(e, PoolKey)]) == 2

    def test_manager_clear(self) -> None:
        p = PoolManager(5)

        p.connection_from_url("http://google.com")
        assert len(p.pools) == 1

        p.clear()
        assert len(p.pools) == 0

    @pytest.mark.parametrize("url", ["http://@", None])
    def test_nohost(self, url: str | None) -> None:
        p = PoolManager(5)
        with pytest.raises(LocationValueError):
            p.connection_from_url(url=url)  # type: ignore[arg-type]

    def test_contextmanager(self) -> None:
        with PoolManager(1) as p:
            p.connection_from_url("http://google.com")
            assert len(p.pools) == 1

        assert len(p.pools) == 0

    def test_http_pool_key_fields(self) -> None:
        """Assert the HTTPPoolKey fields are honored when selecting a pool."""
        connection_pool_kw = {
            "timeout": timeout.Timeout(3.14),
            "retries": retry.Retry(total=6, connect=2),
            "block": True,
            "source_address": "127.0.0.1",
            "blocksize": DEFAULT_BLOCKSIZE + 1,
        }
        p = PoolManager()
        conn_pools = [
            p.connection_from_url("http://example.com/"),
            p.connection_from_url("http://example.com:8000/"),
            p.connection_from_url("http://other.example.com/"),
        ]

        for key, value in connection_pool_kw.items():
            p.connection_pool_kw[key] = value
            conn_pools.append(p.connection_from_url("http://example.com/"))

        assert all(
            x is not y
            for i, x in enumerate(conn_pools)
            for j, y in enumerate(conn_pools)
            if i != j
        )
        # assert all(isinstance(key, PoolKey) for key in p.pools.keys())

    def test_https_pool_key_fields(self) -> None:
        """Assert the HTTPSPoolKey fields are honored when selecting a pool."""
        connection_pool_kw = {
            "timeout": timeout.Timeout(3.14),
            "retries": retry.Retry(total=6, connect=2),
            "block": True,
            "source_address": "127.0.0.1",
            "key_file": "/root/totally_legit.key",
            "cert_file": "/root/totally_legit.crt",
            "cert_reqs": "CERT_REQUIRED",
            "ca_certs": "/root/path_to_pem",
            "ssl_version": "SSLv23_METHOD",
            "blocksize": DEFAULT_BLOCKSIZE + 1,
        }
        p = PoolManager()
        conn_pools = [
            p.connection_from_url("https://example.com/"),
            p.connection_from_url("https://example.com:4333/"),
            p.connection_from_url("https://other.example.com/"),
        ]
        # Asking for a connection pool with the same key should give us an
        # existing pool.
        dup_pools = []

        for key, value in connection_pool_kw.items():
            p.connection_pool_kw[key] = value
            conn_pools.append(p.connection_from_url("https://example.com/"))
            dup_pools.append(p.connection_from_url("https://example.com/"))

        assert all(
            x is not y
            for i, x in enumerate(conn_pools)
            for j, y in enumerate(conn_pools)
            if i != j
        )
        assert all(pool in conn_pools for pool in dup_pools)
        # assert all(isinstance(key, PoolKey) for key in p.pools.keys())

    def test_default_pool_key_funcs_copy(self) -> None:
        """Assert each PoolManager gets a copy of ``pool_keys_by_scheme``."""
        p = PoolManager()
        assert p.key_fn_by_scheme == p.key_fn_by_scheme
        assert p.key_fn_by_scheme is not key_fn_by_scheme

    def test_pools_keyed_with_from_host(self) -> None:
        """Assert pools are still keyed correctly with connection_from_host."""
        ssl_kw = {
            "key_file": "/root/totally_legit.key",
            "cert_file": "/root/totally_legit.crt",
            "cert_reqs": "CERT_REQUIRED",
            "ca_certs": "/root/path_to_pem",
            "ssl_version": "SSLv23_METHOD",
        }
        p = PoolManager(5, **ssl_kw)  # type: ignore[arg-type]
        conns = [p.connection_from_host("example.com", 443, scheme="https")]

        for k in ssl_kw:
            p.connection_pool_kw[k] = "newval"
            conns.append(p.connection_from_host("example.com", 443, scheme="https"))

        assert all(
            x is not y
            for i, x in enumerate(conns)
            for j, y in enumerate(conns)
            if i != j
        )

    def test_https_connection_from_url_case_insensitive(self) -> None:
        """Assert scheme case is ignored when pooling HTTPS connections."""
        p = PoolManager()
        pool = p.connection_from_url("https://example.com/")
        other_pool = p.connection_from_url("HTTPS://EXAMPLE.COM/")

        assert 1 == len(p.pools)
        assert pool is other_pool
        # assert all(isinstance(key, PoolKey) for key in p.pools.keys())

    def test_https_connection_from_host_case_insensitive(self) -> None:
        """Assert scheme case is ignored when getting the https key class."""
        p = PoolManager()
        pool = p.connection_from_host("example.com", scheme="https")
        other_pool = p.connection_from_host("EXAMPLE.COM", scheme="HTTPS")

        assert 1 == len(p.pools)
        assert pool is other_pool
        # assert all(isinstance(key, PoolKey) for key in p.pools.keys())

    def test_https_connection_from_context_case_insensitive(self) -> None:
        """Assert scheme case is ignored when getting the https key class."""
        p = PoolManager()
        context = {"scheme": "https", "host": "example.com", "port": "443"}
        other_context = {"scheme": "HTTPS", "host": "EXAMPLE.COM", "port": "443"}
        pool = p.connection_from_context(context)
        other_pool = p.connection_from_context(other_context)

        assert 1 == len(p.pools)
        assert pool is other_pool
        # assert all(isinstance(key, PoolKey) for key in p.pools.keys())

    def test_http_connection_from_url_case_insensitive(self) -> None:
        """Assert scheme case is ignored when pooling HTTP connections."""
        p = PoolManager()
        pool = p.connection_from_url("http://example.com/")
        other_pool = p.connection_from_url("HTTP://EXAMPLE.COM/")

        assert 1 == len(p.pools)
        assert pool is other_pool
        # assert all(isinstance(key, PoolKey) for key in p.pools.keys())

    def test_http_connection_from_host_case_insensitive(self) -> None:
        """Assert scheme case is ignored when getting the https key class."""
        p = PoolManager()
        pool = p.connection_from_host("example.com", scheme="http")
        other_pool = p.connection_from_host("EXAMPLE.COM", scheme="HTTP")

        assert 1 == len(p.pools)
        assert pool is other_pool
        # assert all(isinstance(key, PoolKey) for key in p.pools.keys())

    def test_assert_hostname_and_fingerprint_flag(self) -> None:
        """Assert that pool manager can accept hostname and fingerprint flags."""
        fingerprint = "92:81:FE:85:F7:0C:26:60:EC:D6:B3:BF:93:CF:F9:71:CC:07:7D:0A"
        p = PoolManager(assert_hostname=True, assert_fingerprint=fingerprint)
        pool = p.connection_from_url("https://example.com/")
        assert 1 == len(p.pools)
        assert isinstance(pool, HTTPSConnectionPool)
        assert pool.assert_hostname
        assert fingerprint == pool.assert_fingerprint

    def test_ssl_keywords_filtered_on_http(self) -> None:
        """Assert SSL-specific kwargs are filtered when creating HTTP pools."""
        fingerprint = "92:81:FE:85:F7:0C:26:60:EC:D6:B3:BF:93:CF:F9:71:CC:07:7D:0A"
        p = PoolManager(assert_hostname=True, assert_fingerprint=fingerprint)
        pool = p.connection_from_url("http://example.com/")
        assert 1 == len(p.pools)
        assert not isinstance(pool, HTTPSConnectionPool)
        with pytest.raises(AttributeError):
            _ = pool.assert_hostname  # type: ignore[attr-defined]
        with pytest.raises(AttributeError):
            _ = pool.assert_fingerprint  # type: ignore[attr-defined]

    def test_http_connection_from_context_case_insensitive(self) -> None:
        """Assert scheme case is ignored when getting the https key class."""
        p = PoolManager()
        context = {"scheme": "http", "host": "example.com", "port": "8080"}
        other_context = {"scheme": "HTTP", "host": "EXAMPLE.COM", "port": "8080"}
        pool = p.connection_from_context(context)
        other_pool = p.connection_from_context(other_context)

        assert 1 == len(p.pools)
        assert pool is other_pool
        # assert all(isinstance(key, PoolKey) for key in p.pools.keys())

    @patch("urllib3.poolmanager.PoolManager.connection_from_host")
    def test_deprecated_no_scheme(self, connection_from_host: mock.MagicMock) -> None:
        connection_from_host.side_effect = ConnectionError("Not attempting connection")
        p = PoolManager()

        with pytest.warns(DeprecationWarning) as records:
            with pytest.raises(ConnectionError):
                p.request(method="GET", url="evil.com://good.com")

        msg = (
            "URLs without a scheme (ie 'https://') are deprecated and will raise an error "
            "in a future version of urllib3. To avoid this DeprecationWarning ensure all URLs "
            "start with 'https://' or 'http://'. Read more in this issue: "
            "https://github.com/urllib3/urllib3/issues/2920"
        )

        assert len(records) == 1
        assert isinstance(records[0].message, DeprecationWarning)
        assert records[0].message.args[0] == msg

        p.clear()

    def test_custom_pool_key(self) -> None:
        """Assert it is possible to define a custom key function."""
        p = PoolManager(10)

        p.key_fn_by_scheme["http"] = lambda x: tuple(x["key"])  # type: ignore[assignment]
        pool1 = p.connection_from_url(
            "http://example.com", pool_kwargs={"key": "value"}
        )
        pool2 = p.connection_from_url(
            "http://example.com", pool_kwargs={"key": "other"}
        )
        pool3 = p.connection_from_url(
            "http://example.com", pool_kwargs={"key": "value", "x": "y"}
        )

        assert 2 == len(p.pools)
        assert pool1 is pool3
        assert pool1 is not pool2

    def test_override_pool_kwargs_url(self) -> None:
        """Assert overriding pool kwargs works with connection_from_url."""
        p = PoolManager()
        pool_kwargs = {"retries": 100, "block": True}

        default_pool = p.connection_from_url("http://example.com/")
        override_pool = p.connection_from_url(
            "http://example.com/", pool_kwargs=pool_kwargs
        )

        assert retry.Retry.DEFAULT == default_pool.retries
        assert not default_pool.block

        assert 100 == override_pool.retries
        assert override_pool.block

    def test_override_pool_kwargs_host(self) -> None:
        """Assert overriding pool kwargs works with connection_from_host"""
        p = PoolManager()
        pool_kwargs = {"retries": 100, "block": True}

        default_pool = p.connection_from_host("example.com", scheme="http")
        override_pool = p.connection_from_host(
            "example.com", scheme="http", pool_kwargs=pool_kwargs
        )

        assert retry.Retry.DEFAULT == default_pool.retries
        assert not default_pool.block

        assert 100 == override_pool.retries
        assert override_pool.block

    def test_pool_kwargs_socket_options(self) -> None:
        """Assert passing socket options works with connection_from_host"""
        p = PoolManager(socket_options=[])
        override_opts = [
            (socket.SOL_SOCKET, socket.SO_REUSEADDR, 1),
            (socket.IPPROTO_TCP, socket.TCP_NODELAY, 1),
        ]
        pool_kwargs = {"socket_options": override_opts}

        default_pool = p.connection_from_host("example.com", scheme="http")
        override_pool = p.connection_from_host(
            "example.com", scheme="http", pool_kwargs=pool_kwargs
        )

        assert default_pool.conn_kw["socket_options"] == []
        assert override_pool.conn_kw["socket_options"] == override_opts

    def test_merge_pool_kwargs(self) -> None:
        """Assert _merge_pool_kwargs works in the happy case"""
        retries = retry.Retry(total=100)
        p = PoolManager(retries=retries)
        merged = p._merge_pool_kwargs({"new_key": "value"})
        assert {"retries": retries, "new_key": "value"} == merged

    def test_merge_pool_kwargs_none(self) -> None:
        """Assert false-y values to _merge_pool_kwargs result in defaults"""
        p = PoolManager(retries=100)
        merged = p._merge_pool_kwargs({})
        assert p.connection_pool_kw == merged
        merged = p._merge_pool_kwargs(None)
        assert p.connection_pool_kw == merged

    def test_merge_pool_kwargs_remove_key(self) -> None:
        """Assert keys can be removed with _merge_pool_kwargs"""
        p = PoolManager(retries=100)
        merged = p._merge_pool_kwargs({"retries": None})
        assert "retries" not in merged

    def test_merge_pool_kwargs_invalid_key(self) -> None:
        """Assert removing invalid keys with _merge_pool_kwargs doesn't break"""
        p = PoolManager(retries=100)
        merged = p._merge_pool_kwargs({"invalid_key": None})
        assert p.connection_pool_kw == merged

    def test_pool_key_holds_the_context_and_nothing_else(self) -> None:
        """Assert a field the context does not name is left to None."""
        key = key_fn_by_scheme["http"](
            {
                "scheme": "HTTP",
                "host": "Example.COM",
                "port": 8080,
                "retries": 3,
                "_proxy_headers": {"A": "b"},
                "socket_options": [(1, 2, 3)],
            }
        )

        expected: dict[str, typing.Any] = dict.fromkeys(PoolKey._fields)
        expected.update(
            key_scheme="http",
            key_host="example.com",
            key_port=8080,
            key_retries=3,
            key__proxy_headers=frozenset({("A", "b")}),
            key_socket_options=((1, 2, 3),),
            key_blocksize=DEFAULT_BLOCKSIZE,
        )

        assert type(key) is PoolKey
        assert key._asdict() == expected

    def test_pool_key_names_the_key_it_does_not_know(self) -> None:
        """Assert an unknown context key is still reported by its name."""
        with pytest.raises(TypeError, match="key_not_a_thing"):
            key_fn_by_scheme["http"](
                {"scheme": "http", "host": "example.com", "not_a_thing": 1}
            )

    def test_pool_key_of_another_class(self) -> None:
        """Assert a custom key class is filled the same way, defaults included."""

        class NarrowKey(typing.NamedTuple):
            key_scheme: str
            key_host: str
            key_blocksize: int | None
            key_port: int | None = 80

        key = _default_key_normalizer(
            NarrowKey,  # type: ignore[arg-type]
            {"scheme": "HTTPS", "host": "Example.COM"},
        )

        assert isinstance(key, NarrowKey)
        assert tuple(key) == ("https", "example.com", DEFAULT_BLOCKSIZE, None)

    def test_pool_manager_no_url_absolute_form(self) -> None:
        """Valides we won't send a request with absolute form without a proxy"""
        p = PoolManager()
        assert p._proxy_requires_url_absolute_form(Url("http://example.com")) is False
        assert p._proxy_requires_url_absolute_form(Url("https://example.com")) is False

    @pytest.mark.parametrize(
        "input_blocksize,expected_blocksize",
        [
            (DEFAULT_BLOCKSIZE, DEFAULT_BLOCKSIZE),
            (None, DEFAULT_BLOCKSIZE),
            (8192, 8192),
        ],
    )
    def test_poolmanager_blocksize(
        self, input_blocksize: int, expected_blocksize: int
    ) -> None:
        """Assert PoolManager sets blocksize properly"""
        p = PoolManager()

        pool_blocksize = p.connection_from_url(
            "http://example.com", {"blocksize": input_blocksize}
        )
        assert pool_blocksize.conn_kw["blocksize"] == expected_blocksize
        assert pool_blocksize._get_conn().blocksize == expected_blocksize

    @pytest.mark.parametrize(
        "url",
        [
            "[a::b%zone]",
            "[a::b%25zone]",
            "http://[a::b%zone]",
            "http://[a::b%25zone]",
        ],
    )
    @patch("urllib3.contrib.resolver.BaseResolver.create_connection")
    def test_e2e_connect_to_ipv6_scoped(
        self, create_connection: MagicMock, url: str
    ) -> None:
        """Checks that IPv6 scoped addresses are properly handled end-to-end.

        This is not strictly speaking a pool manager unit test - this test
        lives here in absence of a better code location for e2e/integration
        tests.
        """
        p = PoolManager()
        conn_pool = p.connection_from_url(url)
        conn = conn_pool._get_conn()
        conn.connect()

        assert create_connection.call_args[0][0] == ("a::b%zone", 80)

    @patch("urllib3.connection.ssl_wrap_socket")
    @patch("urllib3.contrib.resolver.BaseResolver.create_connection")
    def test_e2e_connect_to_ipv6_scoped_tls(
        self, create_connection: MagicMock, ssl_wrap_socket: MagicMock
    ) -> None:
        p = PoolManager()
        conn_pool = p.connection_from_url(
            "https://[a::b%zone]", pool_kwargs={"assert_hostname": False}
        )
        conn = conn_pool._get_conn()
        conn.connect()

        assert ssl_wrap_socket.call_args[1]["server_hostname"] == "a::b"

    def test_thread_safty(self) -> None:
        pool_manager = PoolManager(num_pools=2)

        # thread 1 gets a pool for host x
        pool_1 = pool_manager.connection_from_url("http://host_x:80/")

        # thread 2 gets a pool for host y
        pool_2 = pool_manager.connection_from_url("http://host_y:80/")

        # thread 3 gets a pool for host z
        pool_3 = pool_manager.connection_from_url("http://host_z:80")

        # None of the pools should be closed, since all of them are referenced.
        assert (
            pool_1.pool is None
        )  # it is now actually automatically closed when the bag is full.
        assert pool_2.pool is not None
        assert pool_3.pool is not None

        conn_queue = pool_2.pool
        assert conn_queue.qsize() == 0

        # thread 1 stops.
        del pool_1
        gc.collect()

        # Connection should be closed, because reference to pool_1 is gone.
        assert conn_queue.qsize() == 0


@requires_network()
@pytest.mark.parametrize(
    "happy_eyeballs",
    [False, True],
    ids=["heb_off", "heb_on"],
)
@pytest.mark.parametrize(
    "http_version",
    [11, 20, 30],
    ids=["h1", "h2", "h3"],
)
def test_sync_ech_accepted(happy_eyeballs: bool, http_version: int) -> None:
    if http_version == 30 and not _SYNC_HAS_HTTP3_SUPPORT():
        pytest.skip("Test requires HTTP/3 support")
    if http_version != 30:
        from urllib3.contrib.anytls import IS_NONSTDLIB

        if not IS_NONSTDLIB:
            pytest.skip("Test requires rtls/utls for ECH at TCP level")

    disabled_svn: set[HttpVersion] = set()

    if http_version == 11:
        disabled_svn.add(HttpVersion.h3)
        disabled_svn.add(HttpVersion.h2)
    elif http_version == 20:
        disabled_svn.add(HttpVersion.h11)
        disabled_svn.add(HttpVersion.h3)
    elif http_version == 30:
        disabled_svn.add(HttpVersion.h11)
        disabled_svn.add(HttpVersion.h2)

    conn_info_ref: ConnectionInfo | None = None

    def on_post_connection(conn_info: ConnectionInfo) -> None:
        nonlocal conn_info_ref
        conn_info_ref = conn_info

    pm_kwargs: dict[str, typing.Any] = {
        "resolver": "doh+google://",
        "disabled_svn": disabled_svn,
        "happy_eyeballs": happy_eyeballs,
    }

    with PoolManager(**pm_kwargs) as pm:
        pm.urlopen(
            "GET",
            "https://encryptedsni.com/",
            redirect=False,
            on_post_connection=on_post_connection,
        )

    assert conn_info_ref is not None
    assert conn_info_ref.tls_ech_accepted is True
