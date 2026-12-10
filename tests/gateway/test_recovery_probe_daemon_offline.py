"""A daemon spawned through the recovery-probe fixture stays off the network for plugins.

Regression: the fixture's child env dropped the suite's ``HERMES_DISABLE_LAZY_INSTALLS``, so every
spawned gateway fetched the live plugin catalog and installed its default plugins in the background.
When the published catalog gained a default this Hermes accepts, every daemon test in CI slowed 2-4x
and the peer-room and native-recovery suites timed out with no code change.
"""
import json
from pathlib import Path

import pytest

from tests.gateway.fixtures.local_recovery_probe import child_env, daemon

# This test kills only the child handle returned by its isolated daemon fixture.
pytestmark = pytest.mark.live_system_guard_bypass


def test_a_probe_daemon_never_fetches_the_live_catalog_or_installs_default_plugins(tmp_path):
    root = Path(__file__).resolve().parents[2]
    home, user = tmp_path / 'state', tmp_path / 'user'
    home.mkdir(mode=0o700)
    user.mkdir()
    (home / 'config.yaml').write_text(json.dumps({
        'gateway': {'multiplex_profiles': False},
        'model': {'provider': 'custom', 'default': 'offline', 'base_url': 'http://127.0.0.1:1/v1'},
        'auxiliary': {'title_generation': {'enabled': False}}, 'terminal': {'cwd': str(home)}}))
    env = child_env() | dict(HOME=str(user), USERPROFILE=str(user), HERMES_HOME=str(home), PYTHONPATH=str(root))
    with daemon(root, home, env, barrier=False):
        steps, = [json.loads(p.read_text())['results'] for p in home.glob('installs/*/bootstrap/*.json')]
    assert steps['install_default_plugins'] == {'ok': True, 'skipped': 'lazy-installs-disabled'}, steps
    assert not (home / 'cache' / 'plugin-catalog.json').exists()
