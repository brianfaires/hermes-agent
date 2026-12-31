"""A turn that waits less for memory (a live voice call): a provider that names ``timeout`` is told how
long, one that doesn't is cut off, and ``recall_ahead`` follows the same gates as a prefetch."""

from __future__ import annotations

import threading

import pytest

from agent.memory_manager import MemoryManager
from agent.memory_provider import MemoryProvider


class _Provider(MemoryProvider):
    def __init__(self) -> None:
        self.ahead, self.timeouts, self.release = [], [], threading.Event()

    name = "ext"

    def is_available(self) -> bool:
        return True

    def initialize(self, session_id, **kwargs) -> None: ...

    def get_tool_schemas(self):
        return []

    def recall_ahead(self, query, *, session_id="") -> None:
        self.ahead.append((query, session_id))


class _Told(_Provider):
    def prefetch(self, query, *, session_id="", timeout=None):
        self.timeouts.append(timeout)
        return "best so far"


class _NotTold(_Provider):
    def prefetch(self, query, *, session_id=""):
        self.release.wait(20)
        return "too late"


@pytest.fixture
def manager():
    made = []

    def _make(provider, **kwargs) -> MemoryManager:
        mgr = MemoryManager(**kwargs)
        mgr.add_provider(provider)
        made.append(provider)
        return mgr

    yield _make
    for provider in made:
        provider.release.set()


def test_a_provider_that_names_timeout_is_told_only_when_the_wait_is_shorter(manager):
    provider = _Told()
    mgr = manager(provider)
    assert mgr.prefetch_all("q", timeout=2.0) == "best so far"
    mgr.prefetch_all("q")
    mgr.prefetch_all("q", timeout=60.0)  # no shorter than usual
    assert provider.timeouts == [2.0, None, None]


def test_a_provider_that_does_not_is_cut_off_at_the_limit(manager):
    # Without the limit this would wait out the provider's 20 s inside the manager's 15.
    mgr = manager(_NotTold(), external_prefetch_timeout=15.0)
    done = threading.Event()
    result = []
    threading.Thread(target=lambda: (result.append(mgr.prefetch_all("q", timeout=0.05)), done.set()), daemon=True).start()
    assert done.wait(8)
    assert result == [""]


def test_recall_ahead_reaches_providers_redacted_and_never_from_a_fork(manager):
    provider = _Told()
    mgr = manager(provider)
    key = "sk-" + "a1B2c3D4" * 6
    mgr.recall_ahead(f"is {key} still valid", session_id="s1")
    (query, session_id), = provider.ahead
    assert key not in query and query.startswith("is ") and session_id == "s1"
    mgr._agent_context = "subagent"
    mgr.recall_ahead("who is my dentist", session_id="s1")
    assert len(provider.ahead) == 1


def test_a_provider_without_recall_ahead_ignores_it(manager):
    class _Plain(_Told):
        recall_ahead = MemoryProvider.recall_ahead

    mgr = manager(_Plain())
    mgr.recall_ahead("who is my dentist")
    assert mgr.prefetch_all("who is my dentist", timeout=2.0) == "best so far"
