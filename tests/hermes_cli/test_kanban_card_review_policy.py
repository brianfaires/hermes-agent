"""Card-level ``review_policy``: set at create, read back, forwarded by dispatch to ``kanban.run``.

A restricted passive review worker (``agent.safe_worker_policy``) is opted into on the card itself;
the dispatcher forwards the frozen spec and the owner refuses a dispatch that does not carry it.
Cards created without one keep their exact pre-existing behaviour.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd

SPEC = {"version": 1, "source_revision": "a" * 40, "provider": "custom", "model": "review-model"}


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_REVIEW_POLICY", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


@pytest.fixture
def conn(kanban_home):
    with kbc.connect_closing() as c:
        yield c


def test_policy_persisted_frozen_and_route_filled(conn):
    tid = kb.create_task(conn, title="review", assignee="ang", review_policy=dict(SPEC))
    task = kb.get_task(conn, tid)
    assert task.review_policy == SPEC
    # The card runs on exactly the route the spec names.
    assert (task.model_override, task.provider_override) == ("review-model", "custom")
    # An explicit matching override is accepted.
    tid2 = kb.create_task(conn, title="r2", assignee="ang", review_policy=dict(SPEC),
                          model_override="review-model", provider_override="custom")
    assert kb.get_task(conn, tid2).review_policy == SPEC
    created = next(e for e in kb.list_events(conn, tid) if e.kind == "created")
    assert created.payload["review_policy"] == SPEC


def test_absent_policy_unchanged(conn):
    tid = kb.create_task(conn, title="plain", assignee="ang")
    task = kb.get_task(conn, tid)
    assert task.review_policy is None and task.model_override is None
    created = next(e for e in kb.list_events(conn, tid) if e.kind == "created")
    assert "review_policy" not in created.payload


@pytest.mark.parametrize("bad", [
    {},
    "not-a-dict",
    SPEC | {"extra": 1},
    {k: v for k, v in SPEC.items() if k != "model"},
    SPEC | {"version": 2},
    SPEC | {"version": True},
    SPEC | {"version": "1"},
    SPEC | {"source_revision": "A" * 40},
    SPEC | {"source_revision": "a" * 39},
    SPEC | {"provider": " "},
    SPEC | {"model": 7},
])
def test_invalid_policy_refused_at_create(conn, bad):
    with pytest.raises(ValueError, match="review_policy"):
        kb.create_task(conn, title="bad", assignee="ang", review_policy=bad)
    assert kb.list_tasks(conn) == []


@pytest.mark.parametrize("override", [
    {"model_override": "other-model"},
    {"model_override": "review-model", "provider_override": "openrouter"},
])
def test_mismatched_route_refused_at_create(conn, override):
    with pytest.raises(ValueError, match="review_policy provider/model"):
        kb.create_task(conn, title="bad", assignee="ang", review_policy=dict(SPEC), **override)
    assert kb.list_tasks(conn) == []


def _cli(*argv):
    from hermes_cli import kanban as kc
    parser = argparse.ArgumentParser(prog="hermes", add_help=False)
    sub = parser.add_subparsers(dest="command")
    kc.build_parser(sub)
    return kc.kanban_command(parser.parse_args(["kanban", *argv]))


def test_cli_create_and_show_readback(kanban_home, capsys):
    assert _cli("create", "cli review", "--assignee", "ang", "--review-policy", json.dumps(SPEC), "--json") == 0
    created = json.loads(capsys.readouterr().out)
    assert created["review_policy"] == SPEC and created["model_override"] == "review-model"
    assert _cli("show", created["id"], "--json") == 0
    assert json.loads(capsys.readouterr().out)["task"]["review_policy"] == SPEC
    assert _cli("show", created["id"]) == 0
    assert "restricted, source " + "a" * 40 in capsys.readouterr().out
    # Plain create keeps a null policy.
    assert _cli("create", "plain", "--json") == 0
    assert json.loads(capsys.readouterr().out)["review_policy"] is None


@pytest.mark.parametrize("raw", ["{not json", json.dumps(SPEC | {"version": 2}), "[1]"])
def test_cli_invalid_policy_refused(kanban_home, capsys, raw):
    assert _cli("create", "bad", "--review-policy", raw) != 0
    assert "review" in capsys.readouterr().err
    with kbc.connect_closing() as c:
        assert kb.list_tasks(c) == []


def test_tool_create_and_show_readback(kanban_home):
    from tools import kanban_tools as kt
    out = json.loads(kt._handle_create({"title": "tool review", "assignee": "ang", "review_policy": dict(SPEC)}))
    assert out["ok"], out
    shown = json.loads(kt._handle_show({"task_id": out["task_id"]}))
    assert shown["task"]["review_policy"] == SPEC
    # Models that stringify object arguments get the same validation.
    out2 = json.loads(kt._handle_create({"title": "str", "assignee": "ang", "review_policy": json.dumps(SPEC)}))
    assert out2["ok"], out2
    bad = json.loads(kt._handle_create({"title": "bad", "assignee": "ang", "review_policy": SPEC | {"model": ""}}))
    assert not bad.get("ok") and "review_policy" in json.dumps(bad)
    plain = json.loads(kt._handle_create({"title": "plain", "assignee": "ang"}))
    assert json.loads(kt._handle_show({"task_id": plain["task_id"]}))["task"]["review_policy"] is None


def test_kanban_run_contract_accepts_policy_and_still_forbids_extras():
    from tui_gateway.contracts.registry import CANONICAL_METHODS, canonical_param_problems
    contract = CANONICAL_METHODS["kanban.run"]
    base = {"board": "b", "task_id": "t", "run_id": 1, "claim_lock": "l"}
    assert canonical_param_problems(contract, base) == []
    assert canonical_param_problems(contract, base | {"db": "/x", "review_policy": SPEC}) == []
    assert canonical_param_problems(contract, base | {"model": "forged"}) != []


@pytest.mark.parametrize("with_policy", [False, True])
def test_dispatch_forwards_policy_to_owner(monkeypatch, tmp_path, conn, kanban_home, with_policy):
    """Real create -> _default_spawn env -> worker client params -> owner build_kanban_policy."""
    from gateway.session_contract import SessionActor
    from gateway.session_kanban import build_kanban_policy
    from hermes_cli import kanban_worker_client
    from persistence.core.errors import AuthorityRefusal

    profile = kanban_home / "profiles" / "elias"
    profile.mkdir(parents=True)
    (profile / "config.yaml").write_text("{}\n")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    extra = {"review_policy": dict(SPEC)} if with_policy else {}
    tid = kb.create_task(conn, title="t", assignee="elias", workspace_kind="dir",
                         workspace_path=str(workspace), **extra)
    task = kb.claim_task(conn, tid)
    captured = {}

    def fake_popen(cmd, **kwargs):
        captured.update(env=kwargs["env"])
        kwargs["stdout"].close()
        return SimpleNamespace(pid=4245)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    # A dispatcher running inside a review worker inherits that worker's policy: it must never
    # reach an ordinary card, and a policy card always gets its own frozen spec.
    monkeypatch.setenv("HERMES_KANBAN_REVIEW_POLICY", json.dumps(SPEC | {"source_revision": "c" * 40}))
    kbd._default_spawn(task, str(workspace))
    assert ("HERMES_KANBAN_REVIEW_POLICY" in captured["env"]) is with_policy
    if with_policy:
        assert json.loads(captured["env"]["HERMES_KANBAN_REVIEW_POLICY"]) == SPEC
    actor = SessionActor("owner", str(profile), frozenset({"session:create"}), "transport")
    connection = SimpleNamespace(authority=SimpleNamespace(profile_id=str(profile)), actor=actor, native_owner=True)
    config = {"model": {"default": "review-model", "provider": "custom"},
              "platform_toolsets": {"cli": ["terminal"]}}

    async def owner(params, board_db):
        params = dict(params, db=board_db)
        assert ("review_policy" in params) is with_policy
        policy, _ = build_kanban_policy(connection, params, config)
        assert policy.review_worker is with_policy
        if with_policy:
            assert params["review_policy"] == SPEC
            # The owner refuses this card dispatched without, or with another, policy.
            for forged in ({k: v for k, v in params.items() if k != "review_policy"},
                           params | {"review_policy": SPEC | {"source_revision": "b" * 40}}):
                with pytest.raises(AuthorityRefusal, match="invalid_params"):
                    build_kanban_policy(connection, forged, config)
        captured["resolved"] = True
        return 0

    monkeypatch.setattr(kanban_worker_client, "run", owner)
    with monkeypatch.context() as child:
        # The client process sees exactly the spawn env (Popen env=), not this dispatcher's.
        child.delenv("HERMES_KANBAN_REVIEW_POLICY", raising=False)
        for key, value in captured["env"].items():
            child.setenv(key, value)
        assert kanban_worker_client.main() == 0
        # The client never leaves task identity (including the policy) for the owner's startup.
        assert "HERMES_KANBAN_REVIEW_POLICY" not in os.environ
    assert captured["resolved"]


def test_policy_env_is_task_identity_for_daemon_and_child_scrubbing():
    from agent.delegation_context import KANBAN_ENV_KEYS
    from hermes_cli.gateway_runtime_start import DAEMON_STRIPPED_ENV
    assert "HERMES_KANBAN_REVIEW_POLICY" in KANBAN_ENV_KEYS
    assert "HERMES_KANBAN_REVIEW_POLICY" in DAEMON_STRIPPED_ENV
