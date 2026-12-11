"""R1: real HTTPX DNS offloads must not extend the annotation deadline."""

import asyncio
import faulthandler
import socket
import sys
import threading
from time import monotonic

import httpx
import pytest

from tests.tools import test_tts_audio_tags as _shared
from tests.tools.test_tts_audio_tags import occurrence

# Re-bind the shared fixture by assignment: importing it trips F811 on every test argument.
pilot = _shared.pilot


_REAL_TRANSPORT = httpx.AsyncHTTPTransport


@pytest.fixture
def no_connect(monkeypatch):
    connections = []

    def forbidden_connect(sock, address):
        connections.append(address)
        raise AssertionError("synthetic DNS must never lead to a socket connection")

    monkeypatch.setattr(socket.socket, "connect", forbidden_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden_connect)
    return connections


def test_disabled_control_never_enters_real_dns(pilot, monkeypatch):
    config, calls, spoken, secrets, _, _, speak = pilot
    config["elevenlabs"]["audio_tags"]["mode"] = "disabled"
    lookups = []

    def unexpected_dns(*args, **kwargs):
        lookups.append(args)
        raise AssertionError("disabled annotation must not resolve recipient")

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", _REAL_TRANSPORT)
    monkeypatch.setattr(socket, "getaddrinfo", unexpected_dns)
    with occurrence():
        assert speak()["success"]
    assert spoken[0][0] == "Hello [literal] world."
    assert calls == secrets == lookups == []


def test_real_transport_dns_deadline_returns_original_within_budget(pilot, monkeypatch):
    _, calls, spoken, _, _, _, speak = pilot
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def blocked_dns(*args, **kwargs):
        entered.set()
        print("synthetic DNS entered", file=sys.__stderr__, flush=True)
        try:
            assert release.wait(timeout=8), "finite DNS watchdog did not release"
            print("synthetic DNS released", file=sys.__stderr__, flush=True)
            raise socket.gaierror(socket.EAI_AGAIN, "synthetic resolver unavailable")
        finally:
            finished.set()

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", _REAL_TRANSPORT)
    monkeypatch.setattr(socket, "getaddrinfo", blocked_dns)
    watchdog = threading.Timer(4.0, release.set)
    faulthandler.dump_traceback_later(12, file=sys.__stderr__)
    watchdog.start()
    start = monotonic()
    try:
        with occurrence():
            result = speak()
        elapsed = monotonic() - start
        print(f"annotation returned after {elapsed:.3f}s; DNS finished={finished.is_set()}", flush=True)
        assert entered.is_set()
        assert result["success"]
        assert spoken[0][0] == "Hello [literal] world."
        assert calls == []
        assert elapsed < 3.0, "2s deadline joined blocked DNS executor shutdown"
        assert not finished.is_set(), "caller waited for the resolver"
    finally:
        release.set()
        watchdog.cancel()
        watchdog.join(timeout=5)
        assert finished.wait(timeout=5)
        faulthandler.cancel_dump_traceback_later()


def test_expired_dns_holds_admission_and_cannot_connect_after_release(pilot, monkeypatch, no_connect):
    _, calls, spoken, secrets, _, _, speak = pilot
    mock_transport = httpx.AsyncHTTPTransport
    release = threading.Event()
    workers = []

    def blocked_dns(*args, **kwargs):
        workers.append(threading.current_thread())
        assert release.wait(timeout=8), "test did not release finite synthetic DNS"
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("192.0.2.1", 443))]

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", _REAL_TRANSPORT)
    monkeypatch.setattr(socket, "getaddrinfo", blocked_dns)
    start = monotonic()
    try:
        with occurrence():
            assert speak()["success"]
        assert monotonic() - start < 3.0
        assert len(workers) == 1 and workers[0].is_alive()
        start = monotonic()
        for _ in range(3):
            with occurrence(execution="saturated"):
                assert speak()["success"]
        assert monotonic() - start < 2.0, "saturation must refuse immediately"
        assert len(workers) == 1
        assert secrets == [{"read_only": True, "refresh_if_expiring": False}]
        assert all(item[0] == "Hello [literal] world." for item in spoken)
    finally:
        release.set()
        for worker in workers:
            worker.join(timeout=5)
            assert not worker.is_alive()
    assert no_connect == calls == []
    # Only a new explicit call may use the released slot. Saturation claimed no receipt.
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", mock_transport)
    with occurrence(execution="saturated"):
        assert speak()["success"]
    assert len(calls) == 1
    assert spoken[-1][0] == "[curious] Hello [literal] world."
    with occurrence():
        assert speak()["success"]
    assert len(calls) == 1
    assert spoken[-1][0] == "Hello [literal] world."
    assert no_connect == []


def test_immediate_dns_error_releases_admission(pilot, monkeypatch, no_connect):
    _, calls, spoken, _, _, _, speak = pilot
    mock_transport = httpx.AsyncHTTPTransport
    workers = []

    def failed_dns(*args, **kwargs):
        workers.append(threading.current_thread())
        raise socket.gaierror(socket.EAI_AGAIN, "synthetic immediate DNS error")

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", _REAL_TRANSPORT)
    monkeypatch.setattr(socket, "getaddrinfo", failed_dns)
    start = monotonic()
    with occurrence():
        assert speak()["success"]
    assert monotonic() - start < 3.0
    assert len(workers) == 1
    workers[0].join(timeout=5)
    assert not workers[0].is_alive()
    assert no_connect == calls == []
    assert spoken[0][0] == "Hello [literal] world."
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", mock_transport)
    with occurrence(execution="after-dns-error"):
        assert speak()["success"]
    assert spoken[-1][0] == "[curious] Hello [literal] world."
    assert len(calls) == 1


def test_async_cleanup_stays_bounded_and_does_not_log_discarded_errors(pilot, monkeypatch, caplog):
    _, calls, spoken, _, _, _, speak = pilot
    mock_transport = httpx.AsyncHTTPTransport
    closed = []

    class HeldCleanup(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            calls.append(request)
            await asyncio.Event().wait()

        async def aclose(self):
            try:
                await asyncio.Event().wait()
            finally:
                closed.append(True)
                raise RuntimeError("fixture-private-cleanup-error")

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: HeldCleanup())
    start = monotonic()
    with occurrence():
        assert speak()["success"]
    assert monotonic() - start < 3.0
    assert closed == [True]
    assert len(calls) == 1
    assert spoken[0][0] == "Hello [literal] world."
    assert "fixture-private-cleanup-error" not in caplog.text
    assert "Task was destroyed" not in caplog.text
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", mock_transport)
    with occurrence(execution="after-cleanup"):
        assert speak()["success"]
    assert spoken[-1][0] == "[curious] Hello [literal] world."
