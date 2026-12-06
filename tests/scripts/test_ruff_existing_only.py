"""The normal Ruff resolver can refuse acquisition before even probing uvx."""
from unittest.mock import Mock

import pytest

from scripts.code_health import ruff_runner as runner


@pytest.fixture
def tools(tmp_path, monkeypatch):
    (tmp_path / "pyproject.toml").write_text('[dependency-groups]\ndev = ["ruff==1.2.3"]\n')
    monkeypatch.setattr(runner.sys, "prefix", str(tmp_path / "prefix"))
    monkeypatch.setattr(runner.shutil, "which", lambda name: str(tmp_path / name) if name == "uvx" else None)
    version = Mock(return_value="1.2.3")
    monkeypatch.setattr(runner, "_version_of", version)
    from pm import testenv
    monkeypatch.setattr(testenv, "testenv_python", lambda root: None)
    return tmp_path, version


def test_existing_only_never_probes_uvx_but_default_keeps_fallback(tools):
    root, version = tools
    with pytest.raises(RuntimeError, match="existing"):
        runner.resolve_ruff(root, existing_only=True)
    version.assert_not_called()
    assert runner.resolve_ruff(root) == [str(root / "uvx"), "ruff@1.2.3"]


def test_inherited_strict_policy_uses_existing_selected_test_tool(tools, monkeypatch):
    root, version = tools
    from pm import testenv
    python = root / "test-venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    tool = python.with_name("ruff.exe" if runner.sys.platform == "win32" else "ruff")
    tool.write_text("synthetic ruff")
    tool.chmod(0o755)
    monkeypatch.setattr(testenv, "testenv_python", lambda repo: python)
    monkeypatch.setenv("__HERMES_EXISTING_ONLY", "1")
    assert runner.resolve_ruff(root) == [str(tool)]
    version.assert_called_once_with([str(tool)])
    version.return_value = "9.9.9"
    with pytest.raises(RuntimeError, match="existing"):
        runner.resolve_ruff(root)
    assert all(str(root / "uvx") not in call.args[0] for call in version.call_args_list)


def test_module_existing_only_option_keeps_ruff_arguments_and_exit_status(tools, monkeypatch):
    root, _ = tools
    monkeypatch.setattr(runner, "__file__", str(root / "scripts" / "code_health" / "ruff_runner.py"))
    resolve = Mock(return_value=[str(root / "ruff")])
    monkeypatch.setattr(runner, "resolve_ruff", resolve)
    run = Mock(return_value=type("Result", (), {"returncode": 7})())
    monkeypatch.setattr(runner.subprocess, "run", run)
    assert runner.main(["--existing-only", "check", "example.py"]) == 7
    resolve.assert_called_once_with(root, existing_only=True)
    assert run.call_args.args[0] == [str(root / "ruff"), "check", "example.py"]
