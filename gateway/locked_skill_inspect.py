"""Private read-only projections, not grants or current apply eligibility.

Read exact keys in one SQLite statement: an observer must not combine records
from opposite sides of a concurrent approval/apply. Historical receipts remain
readable after publication; no GitHub query, repair, authorization or file write.
"""
from __future__ import annotations

import json
import math
import re
import time

from gateway.locked_skill_proposals import _PREFIX, _require
from hermes_cli.locked_skill_proposals import (
    _owner, _skill_path, _unique_object, canonical, digest, git, locked, manifest_digest,
)
from persistence.core.errors import AuthorityRefusal as RuntimeStoreError


def identity_display(identity):
    provenance = identity['provenance']
    return {**{key: identity[key] for key in ('user', 'chat', 'profile')},
            **{key: provenance[key] for key in ('platform', 'transport_home', 'runtime_home')},
            'transport_profile': provenance.get('transport_profile')}


def target_display(target):
    return {key: target[key] for key in ('home', 'profile_id', 'owner', 'repository', 'skill', 'path')}


def capture_display(record):
    return {'identity': identity_display(record['candidate']['identity']),
            'target': target_display(record['target']), 'capture_message': record['capture_message']}


def _keys(record, required, optional=()):
    _require(isinstance(record, dict) and set(required) <= record.keys()
             and record.keys() <= set(required) | set(optional), 'invalid_state')


def _text(value):
    return isinstance(value, str) and 0 < len(value) <= 4096 and not any(ord(c) < 32 for c in value)


def _number(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def _hex(value):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{64}', value) is not None


def _inode(value):
    return isinstance(value, list) and len(value) == 3 and all(type(v) is int and v >= 0 for v in value)


def _snapshot(service, keys):
    full = [_PREFIX + key for key in keys]
    with service.db._read_ctx() as conn:
        rows = conn.execute('SELECT key,value FROM state_meta WHERE key IN ('
                            + ','.join('?' for _ in full) + ')', full).fetchall()
    result = {}
    for key, raw in rows:
        value = json.loads(raw, object_pairs_hook=_unique_object)
        _require(isinstance(value, dict), 'invalid_state')
        result[key[len(_PREFIX):]] = value
    return result


def _target(service, skill, target):
    owner = _owner(service.home)
    _require(target['home'] == target['profile_id'] == str(service.home)
             and target['skill'] == skill and target['path'] == _skill_path(skill), 'target_changed')
    _require(all(target[key] == owner[key] for key in ('home', 'owner', 'repository')), 'target_changed')
    _require(target['common_dir'] == git(owner, 'rev-parse', '--path-format=absolute', '--git-common-dir').decode().strip(),
             'target_changed')
    locked(service.home, skill)
    _require(all(_text(v) for v in target_display(target).values()), 'invalid_state')
    return target_display(target)


def _identity(service, identity):
    _keys(identity, ('user', 'chat', 'profile', 'provenance'))
    _require(_text(identity['user']) and identity['user'].isdigit() and identity['user'] == identity['chat']
             and (identity['profile'] is None or _text(identity['profile'])), 'invalid_state')
    provenance = identity['provenance']
    _keys(provenance, ('platform', 'transport_home', 'runtime_home', 'connector'), ('transport_profile',))
    _require(provenance['platform'] == 'telegram' and _text(provenance['connector'])
             and provenance['transport_home'] == provenance['runtime_home'] == str(service.home), 'profile_mismatch')
    service.check_route(identity)
    return identity_display(identity)


def _candidate(service, skill, candidate, fingerprint):
    _keys(candidate, ('target', 'identity'))
    _require(_hex(fingerprint) and digest(canonical(candidate).encode()) == fingerprint, 'invalid_state')
    return _target(service, skill, candidate['target']), _identity(service, candidate['identity'])


def _messages(record, *, confirmed):
    _require(_text(record['capture_message']), 'invalid_state')
    if confirmed:
        _require(_text(record['confirmation_message'])
                 and record['capture_message'] != record['confirmation_message'], 'invalid_state')


def _principal(service, skill, record):
    _keys(record, ('target', 'identity', 'candidate_digest', 'capture_message', 'confirmation_message', 'registered_at'))
    candidate = {key: record[key] for key in ('target', 'identity')}
    target, identity = _candidate(service, skill, candidate, record['candidate_digest'])
    _messages(record, confirmed=True)
    _require(_number(record['registered_at']), 'invalid_state')
    return {'registered': True, 'target': target, 'identity': identity,
            **{key: record[key] for key in ('candidate_digest', 'capture_message', 'confirmation_message', 'registered_at')}}


def _receipt_chain(service, skill, fingerprint, values):
    manifest = values.get('manifest:' + fingerprint)
    _require(manifest is not None, 'not_found')
    _require(manifest['manifest_sha256'] == fingerprint and manifest_digest(manifest) == fingerprint, 'invalid_state')
    _require(all(isinstance(manifest[key], str) and re.fullmatch('[0-9a-f]{40}', manifest[key])
                 for key in ('head', 'base'))
             and all(_hex(manifest[key]) for key in ('pre_sha256', 'post_sha256'))
             and isinstance(manifest['pr_url'], str)
             and re.fullmatch(r'https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/[1-9][0-9]*',
                              manifest['pr_url']) is not None, 'invalid_state')
    target = _target(service, skill, manifest)
    principal = values.get('principal')
    principal_view = _principal(service, skill, principal) if principal is not None else None
    approval, intent, applied, reconciled = [values.get(kind + ':' + fingerprint)
                                           for kind in ('approval', 'intent', 'application', 'reconciliation')]
    approval_view = None
    if approval is not None:
        _keys(approval, ('manifest_sha256', 'identity', 'message', 'candidate_digest', 'approved_at'))
        _require(principal is not None and approval['manifest_sha256'] == fingerprint
                 and approval['identity'] == principal['identity']
                 and approval['candidate_digest'] == principal['candidate_digest']
                 and _text(approval['message']) and _number(approval['approved_at']), 'invalid_state')
        _require(all(manifest[key] == principal['target'][key] for key in
                     ('home', 'profile_id', 'owner', 'repository', 'common_dir', 'skill', 'path')), 'target_changed')
        approval_view = {**approval, 'identity': principal_view['identity']}
    _application_chain(fingerprint, manifest, approval, intent, applied, reconciled)
    return {'target': target, 'manifest': {key: manifest[key] for key in
                ('manifest_sha256', 'head', 'base', 'pre_sha256', 'post_sha256', 'pr_url')},
            'approval': approval_view, 'intent': intent, 'application': applied, 'reconciliation': reconciled,
            'readback_only': True}


def _application_chain(fingerprint, manifest, approval, intent, applied, reconciled):
    if intent is not None:
        _keys(intent, ('post_identity',))
        _require(approval is not None and _inode(intent['post_identity'])
                 and _inode(manifest['file_identity'])
                 and intent['post_identity'][0] == manifest['file_identity'][0]
                 and intent['post_identity'][2] == manifest['file_identity'][2], 'invalid_state')
    if applied is not None:
        _keys(applied, ('applied', 'manifest_sha256', 'post_identity'))
        _require(intent is not None and applied['applied'] is True and applied['manifest_sha256'] == fingerprint
                 and applied['post_identity'] == intent['post_identity'], 'invalid_state')
    if reconciled is not None:
        _keys(reconciled, ('manifest_sha256', 'head', 'completed', 'pre_index_sha256', 'post_index_sha256'))
        _require(applied is not None and reconciled['manifest_sha256'] == fingerprint
                 and reconciled['head'] == manifest['head'] and type(reconciled['completed']) is bool
                 and _hex(reconciled['pre_index_sha256']) and _hex(reconciled['post_index_sha256']), 'invalid_state')


def inspect(service, operation, params):
    """Called only behind the existing exact-profile native operator RPC guard."""
    skill = params['skill']
    _skill_path(skill)
    fingerprint = params.get('digest')
    keys = ['principal']
    if operation == 'receipts':
        keys += [kind + ':' + fingerprint for kind in ('manifest', 'approval', 'intent', 'application', 'reconciliation')]
    elif operation == 'enroll-inspect':
        keys += ['enrollment:' + params['identifier']]
    try:
        values = _snapshot(service, keys)
        if operation == 'receipts':
            return _receipt_chain(service, skill, fingerprint, values)
        if operation == 'principal-inspect':
            principal = values.get('principal')
            if principal is None:
                # Validate the requested target without asserting anything about other profiles.
                from hermes_cli.locked_skill_proposals import qualify
                return {'registered': False, 'target': target_display(qualify(service.home, skill))}
            return _principal(service, skill, principal)
        return _enrollment(service, skill, params['identifier'], values)
    except (KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, RuntimeStoreError):
            raise
        raise RuntimeStoreError('invalid_state') from exc


def _enrollment(service, skill, identifier, values):
    record = values.get('enrollment:' + identifier)
    _require(record is not None, 'not_found')
    _keys(record, ('id', 'target', 'expires'),
          ('candidate', 'candidate_digest', 'capture_message', 'confirmation_message'))
    _require(record['id'] == identifier and _number(record['expires']), 'invalid_state')
    target = _target(service, skill, record['target'])
    result = {'identifier': identifier, 'target': target, 'expires': record['expires'],
              'expired': record['expires'] <= time.time(), 'captured': False, 'confirmed': False}
    if 'candidate' in record:
        candidate_target, identity = _candidate(service, skill, record['candidate'], record['candidate_digest'])
        _require(record['candidate']['target'] == record['target'], 'invalid_state')
        confirmed = 'confirmation_message' in record
        _messages(record, confirmed=confirmed)
        result.update(identity=identity, target=candidate_target, captured=True, confirmed=confirmed,
                      candidate_digest=record['candidate_digest'], capture_message=record['capture_message'])
        if confirmed:
            result['confirmation_message'] = record['confirmation_message']
    else:
        _require(not ({'candidate_digest', 'capture_message', 'confirmation_message'} & record.keys()), 'invalid_state')
    principal = values.get('principal')
    result['registered'] = principal is not None
    if principal is not None:
        _principal(service, skill, principal)
        _require(record.get('candidate_digest') == principal['candidate_digest'], 'target_changed')
    return result
