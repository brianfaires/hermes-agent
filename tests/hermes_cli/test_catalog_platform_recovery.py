"""Catalog startup recommendations require profile intent, not generic credentials.

OS cases simulate only the catalog's os_family input, not interpreter/native OS behavior.
All catalogs/install/report boundaries are local stand-ins; homes and tokens are disposable.
"""
from pathlib import Path

import pytest

from hermes_cli import catalog_platforms as recovery
from hermes_cli import default_plugins, plugin_catalog
from hermes_cli.plugin_catalog import entry_from_mapping


def entry(name="optional-chat", **overrides):
    data = {"name": name, "repo": "https://github.com/example/standin", "sha": "a" * 40,
            "tier": "community", "category": "platform", "title": "Optional Chat",
            "capabilities": {"requires_env": ["HF_TOKEN", "GITHUB_TOKEN"]}}
    data.update(overrides)
    return entry_from_mapping(data, name)


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_DISABLE_LAZY_INSTALLS", raising=False)
    monkeypatch.setattr(recovery, "_attempted", {})
    monkeypatch.setattr(recovery, "_served_env", lambda h: set())
    rows, installs = [], []
    monkeypatch.setattr(plugin_catalog, "load_catalog_live", lambda: rows)
    monkeypatch.setattr(plugin_catalog, "load_catalog_cached", lambda: rows)
    monkeypatch.setattr(plugin_catalog, "load_catalog", lambda: rows)

    def install(h, *, say, entries):
        installs.extend(e.name for e in entries)
        return {"installed": [e.name for e in entries]}

    monkeypatch.setattr(default_plugins, "install_defaults", install)
    (home / ".env").write_text("HF_TOKEN=fake-hf\nGITHUB_TOKEN=fake-github\n", encoding="utf-8")
    return home, rows, installs


@pytest.mark.parametrize("os_input", ["linux", "win32"])
def test_generic_credentials_never_opt_into_non_default(isolated, monkeypatch, os_input):
    from hermes_platform.host import facts
    home, rows, installs = isolated
    monkeypatch.setattr(facts, "os_family", lambda: os_input)
    rows.extend([entry("athena", platforms=["windows"], requires_hermes=">=0.21.0,<0.23.0"),
                 entry()])
    notices = []
    for phase in ("boot", "repeat", "process-restart", "rescan"):
        if phase == "process-restart":
            recovery._attempted.clear()  # new process forgets its in-memory attempts
        if phase == "rescan":
            (home / ".env").write_text("HF_TOKEN=fake-hf\nGITHUB_TOKEN=fake-github\nOTHER=fake\n",
                                       encoding="utf-8")
        assert recovery.recover_in(home, report=notices.append) == []
        assert notices == [], phase
        assert installs == [], phase


@pytest.mark.parametrize("constraint, explanation", [
    ({"platforms": ["windows"]}, "unavailable on linux"),
    ({"requires_hermes": "<0.23.0"}, "needs Hermes <0.23.0"),
])
def test_explicit_incompatible_selection_explains_without_install_advice(
        isolated, monkeypatch, constraint, explanation):
    from hermes_platform.host import facts
    from hermes_cli import plugins_manifest
    home, rows, installs = isolated
    monkeypatch.setattr(facts, "os_family", lambda: "linux")
    monkeypatch.setattr(plugins_manifest, "running_hermes_version", lambda: "0.23.5")
    rows.append(entry(**constraint))
    (home / "config.yaml").write_text("plugins:\n  enabled: [optional-chat]\n", encoding="utf-8")
    notices = []
    assert recovery.recover_in(home, report=notices.append) == []
    assert installs == []
    assert len(notices) == 1
    assert "enabled" in notices[0] and explanation in notices[0]
    assert "hermes plugins install" not in notices[0]


@pytest.mark.parametrize("os_input, catalog_os", [("linux", "linux"), ("win32", "windows")])
def test_explicit_compatible_missing_selection_is_actionable_without_credentials(
        isolated, monkeypatch, os_input, catalog_os):
    from hermes_platform.host import facts
    home, rows, installs = isolated
    monkeypatch.setattr(facts, "os_family", lambda: os_input)
    rows.append(entry(platforms=[catalog_os]))
    (home / "config.yaml").write_text("plugins:\n  enabled: [optional-chat]\n", encoding="utf-8")
    (home / ".env").write_text("", encoding="utf-8")
    notices = []
    assert recovery.recover_in(home, report=notices.append) == []
    assert installs == []
    assert len(notices) == 1
    assert "enabled" in notices[0] and "not installed" in notices[0]
    assert "hermes plugins install optional-chat" in notices[0]
    assert recovery.recover_in(home, report=notices.append) == []
    assert len(notices) == 1


@pytest.mark.parametrize("tier", ["official", "verified"])
def test_compatible_default_recovery_does_not_require_explicit_selection(isolated, tier):
    home, rows, installs = isolated
    rows.append(entry("default-chat", tier=tier, default=True))
    notices = []
    assert recovery.recover_in(home, report=notices.append) == ["default-chat"]
    assert installs == ["default-chat"] and notices == []


def test_community_default_bit_does_not_grant_intent_or_consent(isolated):
    home, rows, installs = isolated
    rows.append(entry(default=True))
    notices = []
    assert recovery.recover_in(home, report=notices.append) == []
    assert installs == [] and notices == []


@pytest.mark.parametrize("constraint", [{"platforms": ["windows"]}, {"requires_hermes": "<0.23.0"}])
def test_incompatible_implicit_default_has_no_install_advice(isolated, monkeypatch, constraint):
    from hermes_platform.host import facts
    from hermes_cli import plugins_manifest
    home, rows, installs = isolated
    monkeypatch.setattr(facts, "os_family", lambda: "linux")
    monkeypatch.setattr(plugins_manifest, "running_hermes_version", lambda: "0.23.5")
    rows.append(entry("default-chat", tier="official", default=True, **constraint))
    notices = []
    assert recovery.recover_in(home, report=notices.append) == []
    assert installs == [] and notices == []


@pytest.mark.parametrize("gate", ["env", "config"])
def test_lazy_install_off_keeps_default_advice_offline(isolated, monkeypatch, gate):
    home, rows, installs = isolated
    rows.append(entry("default-chat", tier="official", default=True))
    if gate == "env":
        monkeypatch.setenv("HERMES_DISABLE_LAZY_INSTALLS", "1")
    else:
        (home / "config.yaml").write_text("security:\n  allow_lazy_installs: false\n", encoding="utf-8")

    def forbid_network():
        pytest.fail("disabled lazy installs must not fetch the catalog")

    monkeypatch.setattr(plugin_catalog, "load_catalog_live", forbid_network)
    notices = []
    assert recovery.recover_in(home, report=notices.append) == []
    assert installs == []
    assert len(notices) == 1 and "allow_lazy_installs is off" in notices[0]
    assert "hermes plugins install default-chat" in notices[0]


def _installed(home, monkeypatch):
    (home / "plugins" / "optional-chat").mkdir(parents=True)
    return ""


def _served(home, monkeypatch):
    monkeypatch.setattr(recovery, "_served_env", lambda h: {"HF_TOKEN", "GITHUB_TOKEN"})
    return ""


def _left_core(home, monkeypatch):
    from hermes_cli import left_core_migration
    feature = left_core_migration.LeftCoreFeature(
        plugin="optional-chat", label="Chat", unchanged="unchanged", in_use=lambda h, **kw: True)
    monkeypatch.setattr(left_core_migration, "LEFT_CORE", (feature,))
    return ""


# Each suppression state: set it up in *home*, return the config.yaml lines it adds.
_SUPPRESSIONS = {
    "disabled": lambda home, monkeypatch: "  disabled: [optional-chat]\n",
    "installed": _installed,
    "removed": lambda home, monkeypatch: "_default_plugins_installed: [optional-chat]\n",
    "served": _served,
    "left-core": _left_core,
}


@pytest.mark.parametrize("state", list(_SUPPRESSIONS))
def test_explicit_selection_preserves_existing_suppression(isolated, monkeypatch, state):
    home, rows, installs = isolated
    rows.append(entry())
    config = "plugins:\n  enabled: [optional-chat]\n" + _SUPPRESSIONS[state](home, monkeypatch)
    (home / "config.yaml").write_text(config, encoding="utf-8")
    notices = []
    assert recovery.recover_in(home, report=notices.append) == []
    assert notices == [] and installs == []


def test_selection_and_attempts_are_home_local(isolated):
    from agent.runtime_scope import bind_profile_scope
    home, rows, installs = isolated
    other = home.parent / "other"
    other.mkdir()
    (other / ".env").write_text("HF_TOKEN=fake-hf\nGITHUB_TOKEN=fake-github\n", encoding="utf-8")
    rows.append(entry())
    (home / "config.yaml").write_text("plugins:\n  enabled: [optional-chat]\n", encoding="utf-8")
    said, other_said = [], []
    with bind_profile_scope(home, hydrate_secrets=False):
        assert recovery.recover_in(home, report=said.append) == []
    with bind_profile_scope(other, hydrate_secrets=False):
        assert recovery.recover_in(other, report=other_said.append) == []
    assert len(said) == 1 and other_said == [] and installs == []
    # A selection added on the secondary home's rescan must not inherit the primary's attempt.
    (other / "config.yaml").write_text("plugins:\n  enabled: [optional-chat]\n", encoding="utf-8")
    with bind_profile_scope(other, hydrate_secrets=False):
        assert recovery.recover_in(other, report=other_said.append) == []
    assert len(other_said) == 1


def test_selected_platform_with_no_required_env_is_still_missing(isolated):
    home, rows, installs = isolated
    rows.append(entry(capabilities={}))
    (home / "config.yaml").write_text("plugins:\n  enabled: [optional-chat]\n", encoding="utf-8")
    notices = []
    assert recovery.recover_in(home, report=notices.append) == []
    assert len(notices) == 1 and "hermes plugins install optional-chat" in notices[0]
    assert installs == []


@pytest.mark.parametrize("allowed", [True, False])
@pytest.mark.parametrize("requires_env", [[], ["HF_TOKEN", "GITHUB_TOKEN"]])
@pytest.mark.parametrize("compatible", [True, False])
def test_explicit_default_without_credentials_gets_notice_not_recovery(
        isolated, monkeypatch, allowed, requires_env, compatible):
    from hermes_cli import plugins_manifest
    home, rows, installs = isolated
    monkeypatch.setattr(plugins_manifest, "running_hermes_version", lambda: "0.23.5")
    rows.append(entry("default-chat", tier="official", default=True,
                      capabilities={"requires_env": requires_env},
                      requires_hermes=">=0.23.0" if compatible else "<0.23.0"))
    monkeypatch.setenv("HERMES_DISABLE_LAZY_INSTALLS", "0" if allowed else "1")
    (home / "config.yaml").write_text("plugins:\n  enabled: [default-chat]\n", encoding="utf-8")
    (home / ".env").write_text("", encoding="utf-8")
    notices = []
    assert recovery.recover_in(home, report=notices.append) == []
    assert installs == []
    assert len(notices) == 1 and "enabled" in notices[0]
    if compatible:
        assert "hermes plugins install default-chat" in notices[0]
        assert ("credential-based startup recovery" if allowed else "allow_lazy_installs is off") in notices[0]
    else:
        assert "needs Hermes <0.23.0" in notices[0]
        assert "hermes plugins install" not in notices[0]
