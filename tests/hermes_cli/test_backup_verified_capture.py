"""Strict capture and inert restore contracts, using only disposable homes."""
import json
import sqlite3
import zipfile
from argparse import Namespace
from pathlib import Path

import pytest

from hermes_cli import backup


def database(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE records (value TEXT)')
        conn.execute("INSERT INTO records VALUES ('committed')")


@pytest.fixture
def capture(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    for rel in ('state.db', 'shared-state.db', 'profiles/work/state.db', 'profiles/extra/state.db'):
        database(home / rel)
    monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setattr(backup, 'get_default_hermes_root', lambda: home)
    def forbidden(*args, **kwargs):
        pytest.fail('external provider/service path was called')
    monkeypatch.setattr(backup, '_collect_external_entries', forbidden)
    monkeypatch.setattr(backup, '_revive_gateway_after_import', forbidden)
    output = tmp_path / 'run' / 'capture.zip'
    output.parent.mkdir(mode=0o700)
    return home, Namespace(output=str(output), keep=0, verified_capture=True)


@pytest.mark.parametrize('missing', ['state.db', 'shared-state.db', 'profiles/work/state.db'])
def test_missing_required_database_refuses_capture(capture, missing):
    home, args = capture
    (home / missing).unlink()
    with pytest.raises((ValueError, SystemExit), match='state.db|coverage'):
        backup.run_backup(args)
    assert not Path(args.output).exists()


def test_capture_manifest_and_wal_restore_without_provider(capture, tmp_path):
    home, args = capture
    for name in ('index.sqlite', 'extensionless'):
        database(home / name)
    conn = sqlite3.connect(home / 'extensionless')
    try:
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute("INSERT INTO records VALUES ('wal-only')")
        conn.commit()
        assert backup.run_backup(args)
    finally:
        conn.close()
    with zipfile.ZipFile(args.output) as archive:
        manifest = json.loads(archive.read('backup-manifest.json'))
        assert set(manifest['homes']) == {'.', 'profiles/work', 'profiles/extra'}
        assert {'extensionless', 'index.sqlite'} <= set(manifest['databases'])
        assert 'extensionless-wal' not in archive.namelist()
    destination = tmp_path / 'verified'
    assert backup.run_import(Namespace(zipfile=args.output, verify_only=True, destination=str(destination))) == 0
    with sqlite3.connect(destination / 'extensionless') as restored:
        assert restored.execute('SELECT value FROM records').fetchall() == [('committed',), ('wal-only',)]
    assert destination.stat().st_mode & 0o777 == 0o700


def test_ordinary_links_are_skipped_and_listed(capture, tmp_path):
    home, args = capture
    (home / 'plugins').mkdir()
    (home / 'plugins' / 'AGENTS.md').write_text('docs')
    (home / 'plugins' / 'CLAUDE.md').symlink_to('AGENTS.md')
    (home / 'linked-dir').symlink_to(home / 'plugins', target_is_directory=True)
    assert backup.run_backup(args)
    with zipfile.ZipFile(args.output) as archive:
        manifest = json.loads(archive.read('backup-manifest.json'))
        assert 'plugins/CLAUDE.md' not in archive.namelist()
        assert archive.read('plugins/AGENTS.md') == b'docs'
    assert manifest['skipped_links'] == ['linked-dir', 'plugins/CLAUDE.md']


def test_linked_required_database_refuses(capture, tmp_path):
    home, args = capture
    (home / 'profiles' / 'work' / 'state.db').unlink()
    database(tmp_path / 'elsewhere.db')
    (home / 'profiles' / 'work' / 'state.db').symlink_to(tmp_path / 'elsewhere.db')
    with pytest.raises(ValueError, match='symlink'):
        backup.run_backup(args)
    assert not Path(args.output).exists()


def test_linked_profile_refuses_coverage(capture, tmp_path):
    home, args = capture
    external = tmp_path / 'external'
    database(external / 'state.db')
    (home / 'profiles' / 'relocated').symlink_to(external, target_is_directory=True)
    with pytest.raises((ValueError, SystemExit), match='relocated'):
        backup.run_backup(args)
    assert not Path(args.output).exists()


@pytest.mark.parametrize('member', ['../escape', '/escape', '_external/provider/data'])
def test_verification_refuses_unsafe_members_before_extract(capture, tmp_path, member):
    _, args = capture
    with zipfile.ZipFile(args.output, 'w') as archive:
        archive.writestr('config.yaml', '{}')
        archive.writestr(member, 'bad')
    destination = tmp_path / 'verified'
    with pytest.raises((ValueError, SystemExit)):
        backup.run_import(Namespace(zipfile=args.output, verify_only=True, destination=str(destination)))
    assert not destination.exists()


def test_unrelated_staging_survives(capture):
    from hermes_cli import backup_staging
    home, args = capture
    stages = []
    for parent in (home, Path(args.output).parent):
        stage = parent / ('.hermes-backup-stage-' + 'a' * 32)
        stage.mkdir(mode=0o700)
        (stage / 'owner.lock').write_bytes(b' ' + backup_staging._marker(stage))
        (stage / 'snapshot.db').write_bytes(b'held')
        stages.append(stage)
    assert backup.run_backup(args)
    for stage in stages:
        assert (stage / 'snapshot.db').read_bytes() == b'held'


def test_snapshot_refusal_does_not_publish(capture, monkeypatch):
    _, args = capture
    monkeypatch.setattr(backup, '_snapshot_db', lambda *a: False)
    with pytest.raises(ValueError, match='incomplete'):
        backup.run_backup(args)
    assert not Path(args.output).exists()


def test_media_kept_runtime_and_archives_excluded(capture):
    home, args = capture
    for name in ('media/photo.png', 'profiles/extra/media/document.pdf', 'browser-profiles/cache',
                 'backups/old.zip', 'profiles/work/backups/old.zip'):
        target = home / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b'fixture')
    assert backup.run_backup(args)
    with zipfile.ZipFile(args.output) as archive:
        assert archive.read('media/photo.png') == b'fixture'
        assert archive.read('profiles/extra/media/document.pdf') == b'fixture'
        assert not any('backups/' in name or 'browser-profiles/' in name for name in archive.namelist())


@pytest.mark.parametrize('change', ['extra_database', 'missing_database', 'invalid_database'])
def test_verify_refuses_manifest_database_mismatch(capture, tmp_path, change):
    _, args = capture
    assert backup.run_backup(args)
    tampered = tmp_path / 'tampered.zip'
    with zipfile.ZipFile(args.output) as original, zipfile.ZipFile(tampered, 'w') as archive:
        manifest = json.loads(original.read('backup-manifest.json'))
        if change == 'extra_database':
            manifest['databases'].append('../outside')
            (tmp_path / 'outside').write_bytes(b'not a database')
        for member in original.namelist():
            if member == 'backup-manifest.json':
                archive.writestr(member, json.dumps(manifest))
            elif change == 'missing_database' and member == 'state.db':
                continue
            elif change == 'invalid_database' and member == 'state.db':
                archive.writestr(member, b'bad SQLite')
            else:
                archive.writestr(member, original.read(member))
    with pytest.raises(ValueError):
        backup.run_import(Namespace(zipfile=str(tampered), verify_only=True, destination=str(tmp_path / 'restored')))
    assert not (tmp_path / 'restored').exists()

