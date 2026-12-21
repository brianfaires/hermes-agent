"""``hermes gateway restart`` names its initiator so the restart notices go to that profile's Telegram.

The gateway attributes a CLI restart to the profile in ``.restart_initiator.json`` (read by
``gateway/restart_audience.py``): ``--initiator`` when given (the release kit runs from a unit with no
profile of its own), else the invoking profile. It is written past the live-session refusal, so a
refused restart names nobody, and for ``--all`` into the host's home before the old host stops.
"""

from __future__ import annotations

import argparse
from types import SimpleNamespace

import pytest

from gateway import run as gateway_run
from gateway.restart_audience import read_restart_initiator
from hermes_cli import gateway as gw
from hermes_cli import gateway_lifecycle_guards, gateway_profile_lifecycle
from hermes_cli.subcommands.gateway import build_gateway_parser


@pytest.fixture
def hermes_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(gw, "_refuse_from_inside_gateway", lambda *a: None)
    monkeypatch.setattr(gateway_profile_lifecycle, "profile_lifecycle", lambda *a: False)
    monkeypatch.setattr(gw, "_guard_named_profile_under_multiplexer", lambda force=False: None)
    return tmp_path


def _parse(*argv):
    parser = argparse.ArgumentParser()
    build_gateway_parser(
        parser.add_subparsers(dest="command"),
        cmd_gateway=lambda a: None, cmd_proxy=lambda a: None, cmd_gateway_enroll=lambda a: None,
    )
    return parser.parse_args(["gateway", *argv])


@pytest.mark.parametrize(("argv", "expected"), [(["--initiator", "ang"], "ang"), ([], "default")])
def test_restart_records_its_initiator_for_the_gateway(hermes_home, monkeypatch, argv, expected):
    monkeypatch.setattr(gateway_lifecycle_guards, "refuse_while_sessions_live", lambda *a: None)
    monkeypatch.setattr(gw, "_dispatch_via_service_manager_if_s6", lambda verb: True)  # stop at the dispatch

    gw._cmd_restart(_parse("restart", *argv))

    assert read_restart_initiator(hermes_home) == expected


def test_a_refused_restart_names_no_initiator(hermes_home, monkeypatch):
    def refuse(*_a):
        raise SystemExit(1)

    monkeypatch.setattr(gateway_lifecycle_guards, "refuse_while_sessions_live", refuse)

    with pytest.raises(SystemExit):
        gw._cmd_restart(_parse("restart", "--initiator", "ang"))

    assert read_restart_initiator(hermes_home) is None


def test_initiator_must_be_a_profile_name():
    with pytest.raises(SystemExit):
        _parse("restart", "--initiator", "../ang")
