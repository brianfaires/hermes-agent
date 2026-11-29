"""Private supported readback over real SDK-backed disposable workflow records."""
from types import SimpleNamespace

import pytest

pytest_plugins = ['tests.plugins.test_locked_skill_boundaries']
pytestmark = pytest.mark.platforms('posix')


def connection(case, **overrides):
    return SimpleNamespace(authority=case.service.authority, native_owner=True,
        actor=SimpleNamespace(profile_id=str(case.home), capabilities={'session:operator'}), **overrides)


async def inspect(case, operation, **params):
    from gateway.locked_skill_endpoints import rpc
    return (await rpc(connection(case), None, {'operation': operation, 'skill': 'ops/example', **params}))['result']


def records(case):
    with case.service.db._read_ctx() as conn:
        return list(conn.execute("SELECT key,value FROM state_meta WHERE key LIKE 'skills.locked_proposals.v1:%' ORDER BY key"))


@pytest.mark.asyncio
async def test_principal_readback_is_exact_private_projection_not_a_grant(workflow):
    from persistence.core.errors import AuthorityRefusal as RuntimeStoreError
    case = workflow
    before = records(case)
    result = await inspect(case, 'principal-inspect')
    assert result['registered'] is True
    assert result['identity']['user'] == result['identity']['chat'] == '101'
    assert result['identity']['runtime_home'] == str(case.home)
    assert result['capture_message'] != result['confirmation_message']
    assert result['target']['skill'] == 'ops/example'
    assert 'fixture-connector' not in str(result)
    assert records(case) == before
    with pytest.raises(RuntimeStoreError):
        case.service.apply(case.fingerprint)


@pytest.mark.asyncio
async def test_receipts_readback_tracks_persisted_chain_after_reconciliation(workflow, monkeypatch):
    from hermes_cli import locked_skill_publication
    case = workflow
    result = await inspect(case, 'receipts', digest=case.fingerprint)
    assert result['approval'] is result['application'] is result['reconciliation'] is None
    case.native(['approve', case.fingerprint])
    approved = await inspect(case, 'receipts', digest=case.fingerprint)
    assert approved['approval']['manifest_sha256'] == case.fingerprint
    assert approved['approval']['identity']['user'] == '101'
    case.service.apply(case.fingerprint)
    applied = await inspect(case, 'receipts', digest=case.fingerprint)
    assert applied['application']['applied'] is True
    assert applied['intent']['post_identity'] == applied['application']['post_identity']
    case.service.reconcile(case.fingerprint)
    # Persisted receipt readback does not silently reauthorize or query a historical PR.
    monkeypatch.setattr(locked_skill_publication, '_read_pull', lambda *a, **k: pytest.fail('network read'))
    before = records(case)
    final = await inspect(case, 'receipts', digest=case.fingerprint)
    assert final['reconciliation']['completed'] is True
    assert final['manifest']['head'] == case.manifest['head']
    assert final['manifest']['post_sha256'] == case.manifest['post_sha256']
    assert final['target']['path'] == case.manifest['path']
    assert 'postimage_hex' not in str(final)
    assert 'fixture-connector' not in str(final)
    assert records(case) == before


@pytest.mark.asyncio
@pytest.mark.parametrize('operation,extra', [
    ('principal-inspect', {}), ('enroll-inspect', {'identifier': 'missing'}),
    ('receipts', {'digest': '0' * 64}),
])
@pytest.mark.parametrize('bad', ['foreign-profile', 'non-owner', 'read-only', 'user-input', 'home-input'])
async def test_inspection_keeps_native_authority_and_closed_payload(workflow, operation, extra, bad):
    from gateway.locked_skill_endpoints import rpc
    from persistence.core.errors import AuthorityRefusal as RuntimeStoreError
    case = workflow
    conn = connection(case)
    params = {'operation': operation, 'skill': 'ops/example', **extra}
    if bad == 'foreign-profile':
        conn.actor.profile_id = str(case.home.parent / 'other')
    elif bad == 'non-owner':
        conn.native_owner = False
    elif bad == 'read-only':
        conn.actor.capabilities = {'session:read'}
    else:
        params['identity' if bad == 'user-input' else 'home'] = 'forged'
    before = records(case)
    with pytest.raises(RuntimeStoreError):
        await rpc(conn, None, params)
    assert records(case) == before


@pytest.mark.asyncio
@pytest.mark.parametrize('operation', ['principal-inspect', 'receipts'])
async def test_inspection_never_discloses_another_skill(workflow, operation):
    from gateway.locked_skill_endpoints import rpc
    from persistence.core.errors import AuthorityRefusal as RuntimeStoreError
    case = workflow
    extra = {'digest': case.fingerprint} if operation == 'receipts' else {}
    with pytest.raises(RuntimeStoreError):
        await rpc(connection(case), None, {'operation': operation, 'skill': 'other/example', **extra})


@pytest.mark.asyncio
async def test_readback_rejects_connector_drift(workflow):
    from persistence.core.errors import AuthorityRefusal as RuntimeStoreError
    case = workflow
    case.runner._adapter_credential_fingerprint = lambda adapter: 'different-connector'
    with pytest.raises(RuntimeStoreError):
        await inspect(case, 'principal-inspect')


@pytest.mark.asyncio
async def test_canonical_wire_dispatches_scoped_reads_and_refuses_authorization_input(workflow):
    from gateway.session_authority import SessionAuthority
    from gateway.session_controls import AuthorityConnection
    case = workflow
    case.runner._draining = False
    authority = SessionAuthority(case.runner, profile_id=str(case.home), instance_id='synthetic',
                                 persistence=case.service.authority.persistence, epoch=1)
    conn = AuthorityConnection(authority, SimpleNamespace(), {
        'user_id': 'uid:synthetic', 'profile_id': str(case.home), 'instance_id': 'synthetic',
        'native_bootstrap': True}, operator=True)
    for operation, extra in [('principal-inspect', {}), ('receipts', {'digest': case.fingerprint})]:
        params = {'operation': operation, 'skill': 'ops/example', **extra}
        result = await conn.dispatch({'id': 1, 'method': 'skills.proposal', 'params': params})
        assert 'result' in result
        denied = await conn.dispatch({'id': 2, 'method': 'skills.proposal', 'params': {**params, 'approval': True}})
        assert denied['error']['data']['reason'] == 'invalid_params'
