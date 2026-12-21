"""Full ``hermes backup``: git checkouts already on GitHub are left out and listed for re-cloning.

A checkout below the Hermes home with a github.com remote (a Kanban workspace, a cloned project)
can be gigabytes the remote already holds. The backup walk prunes it and the summary names its
URL, branch and commit, and warns when it holds work that is not on GitHub. Profile homes and
installed plugin checkouts are always archived. Every probe is offline and runs the gated
workspace git (no repository hooks, filters or transport); any git failure keeps the tree in the
backup.
"""

from __future__ import annotations

import os
import subprocess
from contextlib import suppress
from pathlib import Path
from typing import Optional

from hermes_cli._subprocess_compat import workspace_git
from hermes_cli.sizefmt import format_bytes
from utils.git import run_git


def _git_out(tree: Path, guarded, *args: str) -> str:
    result = run_git(["-C", str(tree), *args], cwd=None, env={**guarded.env, "GIT_OPTIONAL_LOCKS": "0"},
                     timeout=10, git=guarded.git)
    if result.returncode:
        raise subprocess.CalledProcessError(result.returncode, result.args, result.stdout, result.stderr)
    return result.stdout


def github_tree(tree: Path) -> Optional[dict]:
    """Re-clone info when *tree* is a git checkout with a github.com remote, else ``None``.

    Dirty files, stashes and unpushed commits do not keep a tree in the backup: in-progress work
    belongs on a pushed branch. ``uncommitted`` (porcelain lines, untracked included) and
    ``unpushed`` (HEAD commits on no remote-tracking ref) record what the skip leaves out.
    Local refs only: never fetches. Any git error or timeout returns ``None`` so the tree is
    archived as before.
    """
    try:
        guarded = workspace_git(tree)  # one discovery per tree; None: git cannot run hardened here
        if guarded is None:
            return None
        urls = {}
        for line in _git_out(tree, guarded, "config", "--get-regexp", r"^remote\..*\.url$").splitlines():
            key, _, url = line.partition(" ")
            urls.setdefault(key[len("remote."):-len(".url")], url)
        github = [r for r, url in urls.items() if "github.com" in url]
        if not github:
            return None
        containing = {ref.split("/", 1)[0] for ref in _git_out(
            tree, guarded, "for-each-ref", "--contains", "HEAD", "--format=%(refname:short)", "refs/remotes").split()}
        remote = next((r for r in github if r in containing), github[0])
        return {"url": urls[remote], "head": _git_out(tree, guarded, "rev-parse", "HEAD").strip(),
                "branch": _git_out(tree, guarded, "rev-parse", "--abbrev-ref", "HEAD").strip(),
                "uncommitted": len(_git_out(tree, guarded, "status", "--porcelain", "--untracked-files=all").splitlines()),
                "unpushed": int(_git_out(tree, guarded, "rev-list", "--count", "HEAD", "--not", "--remotes"))}
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _tree_bytes(tree: Path) -> int:
    total = 0
    for dirpath, _, filenames in os.walk(tree, followlinks=False):
        for name in filenames:
            with suppress(OSError):
                total += os.lstat(os.path.join(dirpath, name)).st_size
    return total


def skip_github_checkouts(dirpath: Path, rel_dir: Path, names: list[str], skipped: Optional[list]) -> list[str]:
    """*names* (the walk's already link-free subdirectories of *dirpath*) without the GitHub
    checkouts, each recorded in *skipped*. ``None`` (the pre-update backup) skips nothing."""
    if skipped is None:
        return names
    kept = []
    for name in names:
        tree, rel = dirpath / name, rel_dir / name
        info = None
        if rel.parent != Path("profiles") and "plugins" not in rel.parts and os.path.lexists(tree / ".git"):
            info = github_tree(tree)
        if info:
            skipped.append({"path": rel.as_posix(), **info, "bytes": _tree_bytes(tree)})
        else:
            kept.append(name)
    return kept


def print_skipped_github_checkouts(skipped: list[dict]) -> None:
    """The backup summary's re-clone list, and a warning for skipped work not on GitHub."""
    if not skipped:
        return
    trees = sorted(skipped, key=lambda t: t["path"])
    print(f"\n  Skipped {len(trees)} git checkout(s) with a GitHub remote "
          f"({format_bytes(sum(t['bytes'] for t in trees))}); re-clone to restore:\n"
          + "\n".join(f"    {t['path']}/  {t['url']} {t['branch']}@{t['head'][:12]}" for t in trees))
    unsaved = [t for t in trees if t["uncommitted"] or t["unpushed"]]
    if unsaved:
        print(f"\n  WARNING: {len(unsaved)} skipped checkout(s) hold work not on GitHub and not backed up:\n"
              + "\n".join(f"    {t['path']}/  not backed up: {t['uncommitted']} local changes / "
                          f"{t['unpushed']} unpushed commits" for t in unsaved))
