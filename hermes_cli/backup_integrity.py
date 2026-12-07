"""SQLite integrity verification for backups, quick snapshots and restores; ``hermes_cli.backup`` re-exports it.

A store file is verified by its store admin, any other database here.
"""

import json
import os
import shutil
import sqlite3
import stat
import zipfile
from pathlib import Path
from typing import Optional

from persistence.core.admin import AdminUnsupported
from persistence_assembly import open_store_admin
from sqlite_support import read_only_db_uri

from hermes_cli.archive_safe import normalize_archive_parts
from hermes_cli.backup_restore import _extract_member_atomically, _is_store_file, _validate_backup_zip
from hermes_cli.backup_sqlite import _close_quietly
from hermes_cli.sqlite_safe_read import connect_tracked, has_live_connection, read_header_bytes_preopen


def _query_ro_sqlite(path: Path, fn):
    """Run ``fn(conn)`` on a read-only connection to *path*; return ``(value, None)`` or ``(None, exc)``."""
    conn = None
    try:
        conn = connect_tracked(read_only_db_uri(path), uri=True, timeout=1.0, tracking_path=path)
        return fn(conn), None
    except Exception as exc:
        return None, exc
    finally:
        _close_quietly(conn)


# --- SQLite integrity verification ---

_SQLITE_HEADER = b"SQLite format 3\0"

# Above this size ``PRAGMA integrity_check`` (walks every b-tree page — minutes of pegged CPU on a
# 30 GB state.db, reading as a hung ``hermes update``) is replaced by the O(1) header+schema probe.
# Default ceiling above which ``PRAGMA integrity_check`` is skipped in favour of the (O(1)) header +
# structural probe. Sessions databases in the tens of GB are normal for heavy users, so the size-unbounded
# check is never an acceptable default on the update path. See #70553.
DEFAULT_INTEGRITY_CHECK_MAX_BYTES = 2 << 30  # 2 GiB


def verify_sqlite_integrity(
    path: Path, *, check_header: bool = True, run_pragma: bool = True,
    max_bytes: int = DEFAULT_INTEGRITY_CHECK_MAX_BYTES) -> dict:
    """Verify a SQLite database: existence + minimum size, header magic, then a read-only
    ``PRAGMA integrity_check`` (or a cheap structural probe above ``max_bytes``). A store file is
    verified by its store admin, which runs every one of those checks."""
    def _done(message: str, valid: bool = False, size: Optional[int] = None) -> dict:
        return {"valid": valid, "message": message, "size": size}
    if _is_store_file(path):
        admin = open_store_admin(path)
        if isinstance(admin, AdminUnsupported):
            return _done(f"{admin.capability} is unsupported by the {admin.backend_kind} storage backend")
        return admin.verify_file(path, max_bytes=max_bytes)
    try:
        st = path.stat()
    except FileNotFoundError:
        return _done(f"not found: {path}")
    except OSError as exc:
        return _done(f"cannot stat: {exc}")
    size = st.st_size
    if size < 100:  # SQLite minimum viable size (header + 1 page)
        return _done(f"too small ({size} bytes) to be a valid SQLite database", size=size)
    if check_header:
        # Refused when a live connection exists (close() would cancel this process's POSIX locks
        # — see sqlite_safe_read); verification targets offline snapshots/backup artifacts anyway.
        head = read_header_bytes_preopen(path, length=len(_SQLITE_HEADER))
        if head is None:
            return _done("cannot read header", size=size)
        if head != _SQLITE_HEADER:
            return _done(f"missing SQLite header magic (got {head[:16].hex()!r})", size=size)
    if max_bytes > 0 and size > max_bytes:
        # O(1) probe: the header check caught the zeroed signature; reading sqlite_master + page
        # geometry catches malformed-schema and truncated-header-page classes without a data walk.
        _, exc = _query_ro_sqlite(path, lambda c: (
            c.execute("PRAGMA schema_version").fetchone(),
            c.execute("SELECT count(*) FROM sqlite_master").fetchone()))
        if exc is not None:
            kind = "failed" if isinstance(exc, sqlite3.DatabaseError) else "error"
            return _done(f"schema probe {kind}: {exc}", size=size)
        return _done(
            f"size {size:,} bytes exceeds max_bytes {max_bytes:,}; "
            "skipped PRAGMA integrity_check (header + schema probe passed)",
            valid=True, size=size)
    if run_pragma:
        rows, exc = _query_ro_sqlite(
            path, lambda c: [str(r[0]) for r in c.execute("PRAGMA integrity_check")])
        if exc is not None:
            kind = "cannot open database" if isinstance(exc, sqlite3.DatabaseError) else "integrity check error"
            return _done(f"{kind}: {exc}", size=size)
        if rows == ["ok"]:
            return _done("integrity check passed", valid=True, size=size)
        return _done(f"integrity check failed: {'; '.join(rows[:5])}", size=size)
    return _done("header check passed", valid=True, size=size)


def _sqlite_member(path: Path) -> bool:
    # Reading/closing a raw descriptor can drop this process's SQLite locks.
    if path.suffix in {".db", ".sqlite"} or has_live_connection(path):
        return True
    header = read_header_bytes_preopen(path, length=16)
    if header is None:
        raise ValueError(f"Cannot classify coverage member: {path}")
    return header == _SQLITE_HEADER


def _required_members(homes: list[str]) -> set[str]:
    return {str(Path(home) / "state.db") for home in homes} | {"shared-state.db"}


def capture_manifest(root: Path, files: list[tuple[Path, Path]], excluded: set, links: set = frozenset(),
                     git_trees: list = ()) -> dict:
    """Require native root/named-home coverage before publishing a strict capture.

    Native profile metadata resolves custom roots via HERMES_HOME; named homes are
    children of profiles/. Linked homes have no portable mapping and are refused.
    Include marker-less directories too: losing a DB must not erase its obligation.
    """
    if any(p.is_symlink() for p in (root, *root.parents)):
        raise ValueError(f"Unsupported linked coverage root: {root}")
    homes = ["."]
    profiles = root / "profiles"
    if profiles.exists():
        for home in sorted(profiles.iterdir()):
            if home.name.startswith("."):
                continue
            if home.is_symlink() or not home.is_dir():
                raise ValueError(f"Unsupported profile coverage: {home}")
            homes.append(home.relative_to(root).as_posix())
    members = {rel.as_posix() for _, rel in files}
    linked = _required_members(homes) & set(links)
    if linked:
        raise ValueError("Required database is a symlink: " + ", ".join(sorted(linked)))
    missing = _required_members(homes) - members
    if missing:
        raise ValueError("Missing required database coverage: " + ", ".join(sorted(missing)))
    if "backup-manifest.json" in members:
        raise ValueError("Reserved capture member: backup-manifest.json")
    databases = {rel.as_posix() for src, rel in files
                 if not rel.name.endswith(("-wal", "-shm", "-journal")) and _sqlite_member(src)}
    sidecars = {db + suffix for db in databases for suffix in ("-wal", "-shm", "-journal")}
    return {"version": 1, "homes": homes, "required": sorted(_required_members(homes)),
            "members": sorted(members - sidecars), "databases": sorted(databases),
            "excluded_directories": sorted(excluded), "skipped_links": sorted(links),
            "skipped_git": sorted(git_trees, key=lambda t: t["path"]), "excluded_sidecars": sorted(members & sidecars),
            "external_memory": "not collected"}


def _verification_members(zf: zipfile.ZipFile) -> tuple[dict, list[str]]:
    ok, reason = _validate_backup_zip(zf)
    if not ok:
        raise ValueError(reason)
    members = []
    seen = set()
    for info in zf.infolist():
        parts = normalize_archive_parts(info.filename)
        canonical = "/".join(parts)
        mode = info.external_attr >> 16
        if (info.is_dir() or canonical != info.filename or canonical.casefold() in seen
                or parts[0] == "_external" or stat.S_ISLNK(mode)
                or (stat.S_IFMT(mode) and not stat.S_ISREG(mode))):
            raise ValueError(f"Unsupported verification member: {info.filename}")
        seen.add(canonical.casefold())
        members.append(canonical)
    if zf.testzip() is not None:
        raise ValueError("Archive CRC verification failed")
    manifest = json.loads(zf.read("backup-manifest.json"))
    if not isinstance(manifest, dict) or manifest.get("version") != 1:
        raise ValueError("Unsupported capture manifest")
    homes = manifest.get("homes")
    if (not isinstance(homes, list) or "." not in homes
            or any(not isinstance(h, str) or (h != "." and
                   (len(normalize_archive_parts(h)) != 2 or not h.startswith("profiles/"))) for h in homes)):
        raise ValueError("Invalid required home coverage")
    declared = manifest.get("members", [])
    required = _required_members(homes)
    if (set(declared) != set(members) - {"backup-manifest.json"}
            or set(manifest.get("required", [])) != required or not required <= set(declared)
            or not required <= set(manifest.get("databases", []))
            or not set(manifest.get("databases", [])) <= set(declared)):
        raise ValueError("Incomplete capture coverage manifest")
    # A manifest cannot hide a named home that the archive itself contains.
    archived_homes = {"/".join(n.split("/")[:2]) for n in declared if n.startswith("profiles/")}
    if not archived_homes <= set(homes):
        raise ValueError("Undeclared profile coverage")
    return manifest, members


def verify_isolated_archive(args, active_root: Path) -> int:
    """Extract into a newly owned directory; never invoke normal restore lifecycle hooks."""
    if not getattr(args, "destination", None) or any(
            getattr(args, name, False) for name in ("force", "keep_host", "messaging_off")):
        raise ValueError("--verify-only requires --destination and cannot use normal import options")
    destination = Path(args.destination).expanduser().absolute()
    if any(p.is_symlink() for p in (destination, *destination.parents)):
        raise ValueError("Verification destination cannot use symlinks")
    root = active_root.resolve()
    if destination.exists() or destination.is_relative_to(root) or root.is_relative_to(destination):
        raise ValueError("Verification requires a new destination outside the active Hermes root")
    with zipfile.ZipFile(Path(args.zipfile).expanduser()) as zf:
        manifest, members = _verification_members(zf)
        destination.mkdir(mode=0o700)  # no parents=True: never create an unowned parent tree
        try:
            for member in members:
                target = destination / member
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                _extract_member_atomically(zf, member, target, new_file_mode=0o600)
            for path in destination.rglob("*"):
                if path.is_dir():
                    os.chmod(path, 0o700)
                elif path.name != "backup-manifest.json" and _sqlite_member(path):
                    rel = path.relative_to(destination).as_posix()
                    if rel not in manifest["databases"]:
                        raise ValueError(f"Undeclared database: {rel}")
                    result = verify_sqlite_integrity(path, max_bytes=0)
                    if not result["valid"]:
                        raise ValueError(f"Database verification failed: {rel}: {result['message']}")
            if any(not (destination / db).is_file() for db in manifest["databases"]):
                raise ValueError("Missing declared database")
        except BaseException:
            shutil.rmtree(destination)
            raise
    print(f"Verified inert restore: {destination}")
    return 0
