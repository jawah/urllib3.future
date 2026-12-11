from __future__ import annotations

import socket
import threading
from contextlib import contextmanager
from typing import Iterator
from unittest import mock

import pytest
from test.conftest import DNSUDPServer

from urllib3 import PoolManager
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import log as cp_logger
from urllib3.exceptions import InsecureRequestWarning, NewConnectionError

from .. import LogRecorder
from ..conftest import ServerConfig


@contextmanager
def _loser_clears_its_socket(
    connection_cls: type[HTTPConnection],
) -> Iterator[list[bool]]:
    """Hold the IPv4 challenger mid-connect, with a socket it clears once interrupted."""
    release, loser_ready = threading.Event(), threading.Event()
    closed: list[bool] = []
    real_connect = connection_cls.connect

    class VanishingSocket:
        def __init__(self, conn: HTTPConnection) -> None:
            self.conn = conn

        def shutdown(self, how: int) -> None:
            # what the connecting thread does once its I/O gets interrupted.
            self.conn.sock = None

        def close(self) -> None:
            closed.append(True)

    def connect(conn: HTTPConnection) -> None:
        if conn._socket_family != socket.AF_INET:
            assert loser_ready.wait(5)
            return real_connect(conn)
        conn.sock = VanishingSocket(conn)  # type: ignore[assignment]
        loser_ready.set()
        release.wait(5)
        raise OSError("lost the race")

    try:
        with mock.patch.object(connection_cls, "connect", connect):
            yield closed
    finally:
        release.set()


class TestHappyEyeballsOverHTTPS:
    @pytest.mark.parametrize("scheme", ["http", "https"])
    @pytest.mark.parametrize("dns_udp_server", ["timeout"], indirect=True)
    def test_happy_eyeballs_dns_timeout(
        self, scheme: str, dns_udp_server: DNSUDPServer
    ) -> None:
        from urllib3 import ResolverDescription, Timeout
        from urllib3.exceptions import ProtocolError

        host, port = dns_udp_server.address
        resolver = ResolverDescription.from_url(f"dou://{host}:{port}?timeout=1").new()
        try:
            with PoolManager(
                resolver=resolver,
                happy_eyeballs=True,
                timeout=Timeout(connect=1, read=5),
                retries=False,
            ) as manager:
                with pytest.raises(ProtocolError, match="DNS resolution timed out"):
                    manager.request("GET", f"{scheme}://unresponsive.example/")
            assert dns_udp_server.requests
        finally:
            resolver.close()

    @pytest.mark.parametrize("loopback_host", ["127.0.0.1"], indirect=True)
    def test_happy_eyeballs_with_source_address(self, san_server: ServerConfig) -> None:
        from urllib3 import HttpVersion

        with PoolManager(
            resolver="in-memory://default?hosts=dummy.io:127.0.0.2,dummy.io:127.0.0.1",
            happy_eyeballs=True,
            source_address=("127.0.0.1", 0),
            disabled_svn={HttpVersion.h2, HttpVersion.h3},
            cert_reqs=0,
            timeout=5,
        ) as manager:
            with pytest.warns(InsecureRequestWarning):
                response = manager.request(
                    "GET", f"https://dummy.io:{san_server.port}/"
                )
            assert response.status == 200

    def test_fallback_without_threads(
        self, ipv6_san_server: ServerConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def submit_raises(*args: object, **kwargs: object) -> None:
            raise RuntimeError("can't start new thread")

        monkeypatch.setattr(
            "urllib3.connectionpool.ThreadPoolExecutor.submit", submit_raises
        )

        with PoolManager(
            happy_eyeballs=True,
            resolver="in-memory://default?hosts=dummy.io:127.0.0.1,dummy.io:[::1]",
            cert_reqs=0,
        ) as pm:
            with pytest.warns(InsecureRequestWarning):
                response = pm.urlopen(
                    "GET", f"https://dummy.io:{ipv6_san_server.port}/"
                )

        assert response.status == 200

    def test_dual_stack(self, ipv6_san_server: ServerConfig) -> None:
        with PoolManager(
            happy_eyeballs=True,
            resolver="in-memory://default?hosts=dummy.io:127.0.0.1,dummy.io:[::1]",
            cert_reqs=0,
        ) as pm:
            with LogRecorder(target=cp_logger) as logs:
                with pytest.warns(InsecureRequestWarning):
                    r = pm.urlopen("GET", f"https://dummy.io:{ipv6_san_server.port}/")

            attempt_happy_eyeballs: bool = False
            choose_dual_stack: bool = False
            ineligible_records: bool = False

            for log in logs:
                if (
                    not attempt_happy_eyeballs
                    and "Attempting Happy-Eyeball" in log.message
                ):
                    attempt_happy_eyeballs = True
                    continue
                if not choose_dual_stack and "Happy-Eyeball Dual-Stack" in log.message:
                    choose_dual_stack = True
                if not ineligible_records and "Happy-Eyeball Ineligible" in log.message:
                    ineligible_records = True

            assert attempt_happy_eyeballs
            assert choose_dual_stack
            assert not ineligible_records
            assert r.status == 200

    def test_single_stack(self, ipv6_san_server: ServerConfig) -> None:
        with PoolManager(
            happy_eyeballs=True,
            resolver="in-memory://default?hosts=dummy.io:[::2],dummy.io:[::1]",
            cert_reqs=0,
        ) as pm:
            with LogRecorder(target=cp_logger) as logs:
                with pytest.warns(InsecureRequestWarning):
                    r = pm.urlopen("GET", f"https://dummy.io:{ipv6_san_server.port}/")

            attempt_happy_eyeballs: bool = False
            choose_single_stack: bool = False
            ineligible_records: bool = False

            for log in logs:
                if (
                    not attempt_happy_eyeballs
                    and "Attempting Happy-Eyeball" in log.message
                ):
                    attempt_happy_eyeballs = True
                    continue
                if (
                    not choose_single_stack
                    and "Happy-Eyeball Single-Stack" in log.message
                ):
                    choose_single_stack = True
                    continue
                if not ineligible_records and "Happy-Eyeball Ineligible" in log.message:
                    ineligible_records = True

            assert attempt_happy_eyeballs
            assert choose_single_stack
            assert not ineligible_records
            assert r.status == 200

    def test_with_one_tarpit(self, ipv6_san_server: ServerConfig) -> None:
        with PoolManager(
            happy_eyeballs=True,
            resolver="in-memory://default?hosts=dummy.io:240.0.0.0,dummy.io:[::1]",
            cert_reqs=0,
        ) as pm:
            with LogRecorder(target=cp_logger) as logs:
                with pytest.warns(InsecureRequestWarning):
                    r = pm.urlopen("GET", f"https://dummy.io:{ipv6_san_server.port}/")

            attempt_happy_eyeballs: bool = False
            choose_dual_stack: bool = False
            ineligible_records: bool = False

            for log in logs:
                if (
                    not attempt_happy_eyeballs
                    and "Attempting Happy-Eyeball" in log.message
                ):
                    attempt_happy_eyeballs = True
                    continue
                if not choose_dual_stack and "Happy-Eyeball Dual-Stack" in log.message:
                    choose_dual_stack = True
                    continue
                if not ineligible_records and "Happy-Eyeball Ineligible" in log.message:
                    ineligible_records = True

            assert attempt_happy_eyeballs
            assert choose_dual_stack
            assert not ineligible_records
            assert r.status == 200

    def test_loser_clearing_its_socket_during_cleanup(
        self, ipv6_san_server: ServerConfig
    ) -> None:
        with _loser_clears_its_socket(HTTPSConnection) as closed, PoolManager(
            happy_eyeballs=True,
            resolver="in-memory://default?hosts=dummy.io:240.0.0.0,dummy.io:[::1]",
            cert_reqs=0,
        ) as pm:
            with pytest.warns(InsecureRequestWarning):
                r = pm.urlopen("GET", f"https://dummy.io:{ipv6_san_server.port}/")
            assert r.status == 200
        assert closed == [True]

    def test_with_all_tarpit_implicit_timeout(self) -> None:
        """In the synchronous context, using HEB algorithm, we cannot set the infinite wait.
        We have to make sure it fails after a short period of time (by default 5000ms)
        """
        with PoolManager(
            happy_eyeballs=True,
            resolver="in-memory://default?hosts=dummy.io:240.0.0.0,dummy.io:240.0.0.1",
            cert_reqs=0,
            retries=False,
        ) as pm:
            with pytest.raises(NewConnectionError) as exc:
                pm.urlopen("GET", "https://dummy.io/")

            assert (
                "No suitable address to connect to using Happy Eyeballs"
                in exc.value.args[0]
            )
            assert "within 5.0s" in exc.value.args[0]

    def test_with_all_tarpit_explicit_timeout_global(self) -> None:
        with PoolManager(
            happy_eyeballs=True,
            resolver="in-memory://default?hosts=dummy.io:240.0.0.0,dummy.io:240.0.0.1",
            cert_reqs=0,
            retries=False,
            timeout=1,
        ) as pm:
            with pytest.raises(NewConnectionError) as exc:
                pm.urlopen("GET", "https://dummy.io/")

            assert (
                "No suitable address to connect to using Happy Eyeballs"
                in exc.value.args[0]
            )
            assert "within 1s" in exc.value.args[0]

    def test_with_all_tarpit_explicit_timeout_local(self) -> None:
        with PoolManager(
            happy_eyeballs=True,
            resolver="in-memory://default?hosts=dummy.io:240.0.0.0,dummy.io:240.0.0.1",
            cert_reqs=0,
            retries=False,
        ) as pm:
            with pytest.raises(NewConnectionError) as exc:
                pm.urlopen("GET", "https://dummy.io/", timeout=1)

            assert (
                "No suitable address to connect to using Happy Eyeballs"
                in exc.value.args[0]
            )
            assert "within 1s" in exc.value.args[0]
            # we must ensure we can tie the NewConnectionError to a TimeoutError
            # some people relies on it.
            assert exc.value.__cause__ is not None

    def test_ineligible_target(self, ipv6_san_server: ServerConfig) -> None:
        with PoolManager(
            happy_eyeballs=True,
            resolver="in-memory://default?hosts=dummy.io:[::1]",
            cert_reqs=0,
        ) as pm:
            with LogRecorder(target=cp_logger) as logs:
                with pytest.warns(InsecureRequestWarning):
                    r = pm.urlopen("GET", f"https://dummy.io:{ipv6_san_server.port}/")

            attempt_happy_eyeballs: bool = False
            choose_dual_stack: bool = False
            ineligible_records: bool = False

            for log in logs:
                if (
                    not attempt_happy_eyeballs
                    and "Attempting Happy-Eyeball" in log.message
                ):
                    attempt_happy_eyeballs = True
                    continue
                if not choose_dual_stack and "Happy-Eyeball Dual-Stack" in log.message:
                    choose_dual_stack = True
                    continue
                if not ineligible_records and "Happy-Eyeball Ineligible" in log.message:
                    ineligible_records = True

            assert attempt_happy_eyeballs
            assert not choose_dual_stack
            assert ineligible_records
            assert r.status == 200


class TestHappyEyeballsOverHTTP:
    def test_fallback_without_threads(
        self, ipv6_plain_server: ServerConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def submit_raises(*args: object, **kwargs: object) -> None:
            raise RuntimeError("can't start new thread")

        monkeypatch.setattr(
            "urllib3.connectionpool.ThreadPoolExecutor.submit", submit_raises
        )

        with PoolManager(
            happy_eyeballs=True,
            resolver="in-memory://default?hosts=dummy.io:127.0.0.1,dummy.io:[::1]",
        ) as pm:
            response = pm.urlopen("GET", f"http://dummy.io:{ipv6_plain_server.port}/")

        assert response.status == 200

    def test_dual_stack(self, ipv6_plain_server: ServerConfig) -> None:
        with PoolManager(
            happy_eyeballs=True,
            resolver="in-memory://default?hosts=dummy.io:127.0.0.1,dummy.io:[::1]",
            cert_reqs=0,
        ) as pm:
            with LogRecorder(target=cp_logger) as logs:
                r = pm.urlopen("GET", f"http://dummy.io:{ipv6_plain_server.port}/")

            attempt_happy_eyeballs: bool = False
            choose_dual_stack: bool = False
            ineligible_records: bool = False

            for log in logs:
                if (
                    not attempt_happy_eyeballs
                    and "Attempting Happy-Eyeball" in log.message
                ):
                    attempt_happy_eyeballs = True
                    continue
                if not choose_dual_stack and "Happy-Eyeball Dual-Stack" in log.message:
                    choose_dual_stack = True
                if not ineligible_records and "Happy-Eyeball Ineligible" in log.message:
                    ineligible_records = True

            assert attempt_happy_eyeballs
            assert choose_dual_stack
            assert not ineligible_records
            assert r.status == 200

    def test_single_stack(self, ipv6_plain_server: ServerConfig) -> None:
        with PoolManager(
            happy_eyeballs=True,
            resolver="in-memory://default?hosts=dummy.io:[::2],dummy.io:[::1]",
            cert_reqs=0,
        ) as pm:
            with LogRecorder(target=cp_logger) as logs:
                r = pm.urlopen("GET", f"http://dummy.io:{ipv6_plain_server.port}/")

            attempt_happy_eyeballs: bool = False
            choose_single_stack: bool = False
            ineligible_records: bool = False

            for log in logs:
                if (
                    not attempt_happy_eyeballs
                    and "Attempting Happy-Eyeball" in log.message
                ):
                    attempt_happy_eyeballs = True
                    continue
                if (
                    not choose_single_stack
                    and "Happy-Eyeball Single-Stack" in log.message
                ):
                    choose_single_stack = True
                    continue
                if not ineligible_records and "Happy-Eyeball Ineligible" in log.message:
                    ineligible_records = True

            assert attempt_happy_eyeballs
            assert choose_single_stack
            assert not ineligible_records
            assert r.status == 200

    def test_with_one_tarpit(self, ipv6_plain_server: ServerConfig) -> None:
        with PoolManager(
            happy_eyeballs=True,
            resolver="in-memory://default?hosts=dummy.io:240.0.0.0,dummy.io:[::1]",
            cert_reqs=0,
        ) as pm:
            with LogRecorder(target=cp_logger) as logs:
                r = pm.urlopen("GET", f"http://dummy.io:{ipv6_plain_server.port}/")

            attempt_happy_eyeballs: bool = False
            choose_dual_stack: bool = False
            ineligible_records: bool = False

            for log in logs:
                if (
                    not attempt_happy_eyeballs
                    and "Attempting Happy-Eyeball" in log.message
                ):
                    attempt_happy_eyeballs = True
                    continue
                if not choose_dual_stack and "Happy-Eyeball Dual-Stack" in log.message:
                    choose_dual_stack = True
                    continue
                if not ineligible_records and "Happy-Eyeball Ineligible" in log.message:
                    ineligible_records = True

            assert attempt_happy_eyeballs
            assert choose_dual_stack
            assert not ineligible_records
            assert r.status == 200

    def test_loser_clearing_its_socket_during_cleanup(
        self, ipv6_plain_server: ServerConfig
    ) -> None:
        with _loser_clears_its_socket(HTTPConnection) as closed, PoolManager(
            happy_eyeballs=True,
            resolver="in-memory://default?hosts=dummy.io:240.0.0.0,dummy.io:[::1]",
        ) as pm:
            r = pm.urlopen("GET", f"http://dummy.io:{ipv6_plain_server.port}/")
            assert r.status == 200
        assert closed == [True]

    def test_with_all_tarpit_implicit_timeout(self) -> None:
        """In the synchronous context, using HEB algorithm, we cannot set the infinite wait.
        We have to make sure it fails after a short period of time (by default 5000ms)
        """
        with PoolManager(
            happy_eyeballs=True,
            resolver="in-memory://default?hosts=dummy.io:240.0.0.0,dummy.io:240.0.0.1",
            cert_reqs=0,
            retries=False,
        ) as pm:
            with pytest.raises(NewConnectionError) as exc:
                pm.urlopen("GET", "http://dummy.io/")

            assert (
                "No suitable address to connect to using Happy Eyeballs"
                in exc.value.args[0]
            )
            assert "within 5.0s" in exc.value.args[0]

    def test_with_all_tarpit_explicit_timeout_global(self) -> None:
        with PoolManager(
            happy_eyeballs=True,
            resolver="in-memory://default?hosts=dummy.io:240.0.0.0,dummy.io:240.0.0.1",
            cert_reqs=0,
            retries=False,
            timeout=1,
        ) as pm:
            with pytest.raises(NewConnectionError) as exc:
                pm.urlopen("GET", "http://dummy.io/")

            assert (
                "No suitable address to connect to using Happy Eyeballs"
                in exc.value.args[0]
            )
            assert "within 1s" in exc.value.args[0]

    def test_with_all_tarpit_explicit_timeout_local(self) -> None:
        with PoolManager(
            happy_eyeballs=True,
            resolver="in-memory://default?hosts=dummy.io:240.0.0.0,dummy.io:240.0.0.1",
            cert_reqs=0,
            retries=False,
        ) as pm:
            with pytest.raises(NewConnectionError) as exc:
                pm.urlopen("GET", "http://dummy.io/", timeout=1)

            assert (
                "No suitable address to connect to using Happy Eyeballs"
                in exc.value.args[0]
            )
            assert "within 1s" in exc.value.args[0]
            # we must ensure we can tie the NewConnectionError to a TimeoutError
            # some people relies on it.
            assert exc.value.__cause__ is not None

    def test_ineligible_target(self, ipv6_plain_server: ServerConfig) -> None:
        with PoolManager(
            happy_eyeballs=True,
            resolver="in-memory://default?hosts=dummy.io:[::1]",
            cert_reqs=0,
        ) as pm:
            with LogRecorder(target=cp_logger) as logs:
                r = pm.urlopen("GET", f"http://dummy.io:{ipv6_plain_server.port}/")

            attempt_happy_eyeballs: bool = False
            choose_dual_stack: bool = False
            ineligible_records: bool = False

            for log in logs:
                if (
                    not attempt_happy_eyeballs
                    and "Attempting Happy-Eyeball" in log.message
                ):
                    attempt_happy_eyeballs = True
                    continue
                if not choose_dual_stack and "Happy-Eyeball Dual-Stack" in log.message:
                    choose_dual_stack = True
                    continue
                if not ineligible_records and "Happy-Eyeball Ineligible" in log.message:
                    ineligible_records = True

            assert attempt_happy_eyeballs
            assert not choose_dual_stack
            assert ineligible_records
            assert r.status == 200
