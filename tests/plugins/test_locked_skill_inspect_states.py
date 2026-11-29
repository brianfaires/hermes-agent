"""Malformed/missing/expired state is not evidence or an authorization repair."""
from types import SimpleNamespace

import pytest

from tests.plugins.test_locked_skill_inspect import inspect, records

pytest_plugins = ['tests.plugins.test_locked_skill_boundaries']
pytestmark = pytest.mark.platforms('posix')


@pytest.mark.asyncio
@pytest.mark.parametrize('corruption', ['identity-extra', 'same-message', 'wrong-home', 'bad-digest', 'approval-extra',
                                     'application-without-intent', 'reconciliation-without-application', 'malformed-json',
                                     'malformed-manifest'])
async def test_corrupt_readback_fails_closed(workflow, corruption):
    from gateway.locked_skill_proposals import _read, _save, _PREFIX
    from persistence.core.errors import AuthorityRefusal as RuntimeStoreError
    case = workflow
    case.native(['approve', case.fingerprint])
    def damage(conn):
        principal = _read(conn, 'principal')
        changes = {
            'identity-extra': lambda: principal['identity'].update({'unrelated-secret': 'must-not-disclose'}),
            'same-message': lambda: principal.update(confirmation_message=principal['capture_message']),
            'wrong-home': lambda: principal['target'].update(home=str(case.home.parent)),
            'bad-digest': lambda: principal.update(candidate_digest='0' * 64),
        }
        if corruption in changes:
            changes[corruption]()
        _save(conn, 'principal', principal)
        if corruption == 'approval-extra':
            approval = _read(conn, 'approval:' + case.fingerprint)
            approval['unrelated-secret'] = 'must-not-disclose'
            _save(conn, 'approval:' + case.fingerprint, approval)
        if corruption == 'application-without-intent':
            _save(conn, 'application:' + case.fingerprint, {'applied': True, 'manifest_sha256': case.fingerprint,
                                                         'post_identity': [1, 2, 420]})
        if corruption == 'reconciliation-without-application':
            _save(conn, 'reconciliation:' + case.fingerprint, {})
        if corruption == 'malformed-json':
            conn.execute('UPDATE state_meta SET value=? WHERE key=?', ('{"identity":', _PREFIX + 'principal'))
        if corruption == 'malformed-manifest':
            manifest = _read(conn, 'manifest:' + case.fingerprint)
            manifest['head'] = []
            _save(conn, 'manifest:' + case.fingerprint, manifest)
    case.service.db._execute_write(damage)
    before = records(case)
    with pytest.raises(RuntimeStoreError):
        await inspect(case, 'receipts', digest=case.fingerprint)
    assert records(case) == before


@pytest.mark.asyncio
@pytest.mark.parametrize('component', [0, 2])
async def test_receipt_inspection_rejects_identity_inconsistent_with_frozen_manifest(workflow, component):
    from gateway.locked_skill_proposals import _read, _save
    from persistence.core.errors import AuthorityRefusal as RuntimeStoreError
    case = workflow
    case.native(['approve', case.fingerprint])
    case.service.apply(case.fingerprint)
    case.service.reconcile(case.fingerprint)
    def damage(conn):
        for kind in ('intent', 'application'):
            record = _read(conn, kind + ':' + case.fingerprint)
            record['post_identity'][component] ^= 0o111
            _save(conn, kind + ':' + case.fingerprint, record)
    case.service.db._execute_write(damage)
    before = records(case)
    with pytest.raises(RuntimeStoreError, match='invalid_state'):
        await inspect(case, 'receipts', digest=case.fingerprint)
    assert records(case) == before


def test_missing_and_expired_enrollment_read_is_not_a_write_or_extension(owned, monkeypatch):
    from gateway.locked_skill_proposals import Proposals
    from gateway.locked_skill_inspect import inspect
    import contextlib
    from persistence_assembly import open_persistence, profile_scope
    from persistence.core.errors import AuthorityRefusal as RuntimeStoreError
    home, _, _ = owned
    with contextlib.closing(open_persistence(profile_scope(home=home))) as db:
        service = Proposals(SimpleNamespace(profile_id=str(home), persistence=db))
        assert inspect(service, 'principal-inspect', {'skill': 'ops/example'})['registered'] is False
        with pytest.raises(RuntimeStoreError, match='not_found'):
            inspect(service, 'enroll-inspect', {'skill': 'ops/example', 'identifier': 'missing'})
        challenge = service.enrollment_start('ops/example')
        params = {'skill': 'ops/example', 'identifier': challenge['id']}
        pending = inspect(service, 'enroll-inspect', params)
        assert pending['captured'] is pending['confirmed'] is pending['expired'] is False
        monkeypatch.setattr('gateway.locked_skill_inspect.time.time', lambda: challenge['expires'] + 1)
        expired = inspect(service, 'enroll-inspect', params)
        assert expired['expired'] is True
        assert expired['expires'] == challenge['expires']
        with pytest.raises(RuntimeStoreError, match='stale_enrollment'):
            service.enrollment_finish(challenge['id'], '0' * 64)
