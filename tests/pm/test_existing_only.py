"""Existing-only composition reads synthetic selections without repairing them."""
from __future__ import annotations

import json
import os

import pytest

from pm import environments, install, paths, registry, testenv
from pm.lock import Facts
from pm.package import Package
from pm.store import current_target


class PreviewTool(Package):
    name = "previewtool"
    optional = True

    def binary(self, entry, target):
        return entry / "tool"


@pytest.fixture
def recorded_tool(tmp_path, monkeypatch):
    root = tmp_path / "tools"
    root.mkdir()
    entry = root / "previewtool-1"
    entry.mkdir()
    binary = entry / "tool"
    binary.write_text("synthetic tool")
    binary.chmod(0o755)
    lock = tmp_path / "lock.json"
    lock.write_text(json.dumps({"schema": 1, "packages": {"previewtool": {"version": "1"}}}))
    monkeypatch.setattr(paths, "lockfile_path", lambda: lock)
    monkeypatch.setattr(paths, "store_root", lambda: root)
    monkeypatch.setattr(paths, "writable_store_root", lambda: root)
    monkeypatch.setattr(paths, "facts_path", lambda: root / "facts.json")
    registry.all_packages()
    monkeypatch.setitem(registry._packages, "previewtool", PreviewTool())
    (root / "facts.json").write_text(json.dumps({"schema": 1, "packages": {
        "previewtool": {"entry": entry.name, "version": "1", "target": current_target(),
                        "env": {"PREVIEW_TOOL": str(binary)}}}}))
    return root, binary, lock


@pytest.mark.platforms("posix")
def test_existing_only_refuses_repair_but_default_still_heals(recorded_tool):
    root, binary, _ = recorded_tool
    before = (root / "facts.json").read_bytes()
    binary.chmod(0o644)
    with pytest.raises(RuntimeError, match="previewtool"):
        install.env_for("previewtool", existing_only=True, base_env={"PATH": "inherited"})
    assert binary.stat().st_mode & 0o111 == 0
    assert (root / "facts.json").read_bytes() == before
    assert install.env_for("previewtool", base_env={})["PREVIEW_TOOL"] == str(binary)
    assert os.access(binary, os.X_OK)


@pytest.mark.parametrize("damaged", ["facts", "lock", "binary"])
def test_existing_only_refuses_missing_or_corrupt_record_without_writes(recorded_tool, damaged):
    root, binary, lock = recorded_tool
    if damaged == "binary":
        binary.unlink()
    else:
        (root / "facts.json" if damaged == "facts" else lock).write_text("not json")
    before = {p: p.read_bytes() for p in root.parent.rglob("*") if p.is_file()}
    with pytest.raises((RuntimeError, ValueError)):
        install.env_for("previewtool", existing_only=True, base_env={})
    assert {p: p.read_bytes() for p in root.parent.rglob("*") if p.is_file()} == before


def test_existing_only_uses_recorded_pin_and_skips_uninstalled_optional_tools(recorded_tool, monkeypatch):
    root, binary, _ = recorded_tool
    assert install.env_for("previewtool", existing_only=True, base_env={}) == {"PREVIEW_TOOL": str(binary)}
    (root / "facts.json").write_text('{"schema":1,"packages":{}}')
    assert install.env_for("previewtool", existing_only=True, base_env={}) == {}
    monkeypatch.setattr(registry.get_package("previewtool"), "optional", False)
    with pytest.raises(RuntimeError, match="previewtool"):
        install.env_for("previewtool", existing_only=True, base_env={})


@pytest.fixture
def recorded_activation(tmp_path, monkeypatch, recorded_tool):
    project = tmp_path / "project"
    project.mkdir()
    for name in environments.ACTIVATION_INPUTS:
        path = project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("synthetic input")
    state = tmp_path / "install"
    monkeypatch.setattr(environments, "install_state_dir", lambda root: state)
    monkeypatch.setattr(testenv, "install_state_dir", lambda root: state)
    app = state / "environments" / "app" / "venv"
    app.mkdir(parents=True)
    (app / "pyvenv.cfg").write_text("version_info = 3.14.0\n")
    environments.site_packages(app).mkdir(parents=True)
    app_python = environments.venv_python(app)
    app_python.parent.mkdir(parents=True, exist_ok=True)
    app_python.write_text("synthetic python")
    app_python.chmod(0o755)
    Facts(state / "facts.json").record_state("venv", "stamp", [], environment=app)
    generation = "gen-" + "a" * 32
    testroot = state / "test-environment"
    venv = testroot / generation / "venv"
    testpython = environments.venv_python(venv)
    testpython.parent.mkdir(parents=True)
    testpython.write_text("synthetic python")
    testpython.chmod(0o755)
    (venv / "pyvenv.cfg").write_text("version_info = 3.14.0\n")
    (testroot / "active.json").write_text(json.dumps({"generation": generation}))
    environments.record_activation_inputs(state / "inputs", environments.activation_input_mtimes(project),
                                         project, test_environment=True)
    monkeypatch.setattr(registry, "all_packages", lambda: ["previewtool"])
    return project, state, testpython


def test_strict_activation_requires_current_complete_selection(recorded_activation):
    project, state, testpython = recorded_activation
    env = environments.activation_environment(project, existing_only=True)
    assert env["__HERMES_EXISTING_ONLY"] == "1"
    assert env["__HERMES_TEST_PYTHON"] == str(testpython)
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"
    (state / "inputs" / ".project-root").write_text(str(project.parent))
    with pytest.raises(RuntimeError, match="activation"):
        environments.activation_environment(project, existing_only=True)


@pytest.mark.parametrize("missing", ["facts.json", "inputs/uv.lock", "test-environment/active.json"])
def test_strict_activation_refuses_incomplete_state(recorded_activation, missing):
    project, state, _ = recorded_activation
    (state / missing).unlink()
    with pytest.raises(RuntimeError):
        environments.activation_environment(project, existing_only=True)


def test_failed_composer_emits_no_partial_exports(recorded_activation, monkeypatch, capsys):
    project, state, _ = recorded_activation
    monkeypatch.setattr(environments, "__file__", str(project / "pm" / "environments.py"))
    (state / "inputs" / "uv.lock").unlink()
    with pytest.raises(RuntimeError):
        environments.main(["--format", "sh", "--existing-only"])
    assert capsys.readouterr().out == ""
