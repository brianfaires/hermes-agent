"""Full backups skip git checkouts with a GitHub remote, and record them (with unsaved-work counts) for re-cloning."""
import subprocess
import zipfile
from argparse import Namespace
from pathlib import Path

import pytest

from hermes_cli import backup, backup_github

GITHUB = "https://github.com/example/repo.git"


def git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "init.defaultBranch=main",
                    "-C", str(cwd), *args], check=True, capture_output=True)


@pytest.fixture
def make_tree(tmp_path):
    """A checkout cloned from a local bare repo whose origin URL reads as GitHub."""
    def make(rel, url=GITHUB):
        bare = tmp_path / "remotes" / rel.replace("/", "_")
        bare.mkdir(parents=True)
        git(bare, "init", "--bare", "-q")
        tree = tmp_path / "home" / rel
        tree.mkdir(parents=True)
        git(tree, "init", "-q")
        (tree / "README").write_text("hi")
        (tree / ".gitignore").write_text("build/\n")
        git(tree, "add", ".")
        git(tree, "commit", "-qm", "init")
        git(tree, "remote", "add", "origin", str(bare))
        git(tree, "push", "-q", "origin", "HEAD:main")
        git(tree, "fetch", "-q", "origin")
        git(tree, "remote", "set-url", "origin", url)  # refs/remotes/origin/main already contains HEAD
        return tree
    return make


def walk(home, skipped_git):
    return {rel.as_posix() for _, rel in backup._iter_backup_files(home, home.parent / "out.zip",
                                                                     skipped_git=skipped_git)}


def test_clean_pushed_github_tree_skipped_and_recorded(make_tree, tmp_path):
    tree = make_tree("kanban/boards/b/workspaces/t_1/repo")
    (tree / "build").mkdir()
    (tree / "build" / "out.o").write_bytes(b"x" * 10)  # ignored: regenerable
    home = tmp_path / "home"
    (home / "config.yaml").write_text("{}")
    skipped = []
    assert walk(home, skipped) == {"config.yaml"}
    [entry] = skipped
    assert entry["path"] == "kanban/boards/b/workspaces/t_1/repo"
    assert entry["url"] == GITHUB and entry["branch"] == "main" and len(entry["head"]) == 40
    assert entry["bytes"] > 0


def _edit(tree, *then):
    (tree / "README").write_text("edited")
    if then:
        git(tree, *then)


def _add_new(tree):
    (tree / "new").write_text("n")
    git(tree, "add", "new")


_CHANGES = {
    "dirty": _edit,
    "staged": _add_new,
    "untracked": lambda tree: (tree / "notes.txt").write_text("n"),
    "unpushed": lambda tree: _edit(tree, "commit", "-qam", "local"),
    "stash": lambda tree: _edit(tree, "stash", "-q"),
}


@pytest.mark.parametrize("change, uncommitted, unpushed", [
    ("dirty", 1, 0), ("staged", 1, 0), ("untracked", 1, 0), ("unpushed", 0, 1), ("stash", 0, 0)])
def test_in_progress_github_tree_skipped_with_counts(make_tree, tmp_path, change, uncommitted, unpushed):
    _CHANGES[change](make_tree("work/repo"))
    skipped = []
    assert walk(tmp_path / "home", skipped) == set()
    [entry] = skipped
    assert (entry["uncommitted"], entry["unpushed"]) == (uncommitted, unpushed)


@pytest.mark.parametrize("change", ["not_github", "git_fails", "git_refused"])
def test_tree_without_github_copy_is_kept(make_tree, tmp_path, monkeypatch, change):
    make_tree("work/repo", url="https://gitlab.com/x/y.git" if change == "not_github" else GITHUB)
    if change == "git_fails":
        def boom(*args, **kwargs):
            raise subprocess.TimeoutExpired("git", 10)
        monkeypatch.setattr(backup_github, "run_git", boom)
    elif change == "git_refused":  # no hardened git for this checkout: never probe it unguarded
        monkeypatch.setattr(backup_github, "workspace_git", lambda *args, **kwargs: None)
    skipped = []
    assert "work/repo/README" in walk(tmp_path / "home", skipped)
    assert skipped == []


def test_profile_home_git_tree_is_kept(make_tree, tmp_path):
    make_tree("profiles/p")
    skipped = []
    assert "profiles/p/README" in walk(tmp_path / "home", skipped)
    assert skipped == []


@pytest.mark.parametrize("rel", ["plugins/some-plugin", "profiles/p/plugins/some-plugin"])
def test_installed_plugin_checkouts_are_kept(make_tree, tmp_path, rel):
    make_tree(rel)
    skipped = []
    assert f"{rel}/README" in walk(tmp_path / "home", skipped)
    assert skipped == []


def test_root_hermes_agent_carve_out_unchanged(make_tree, tmp_path):
    make_tree("hermes-agent", url="https://gitlab.com/x/y.git")
    skipped = []
    assert walk(tmp_path / "home", skipped) == set()
    assert skipped == []


def test_skipping_is_opt_in(make_tree, tmp_path):
    make_tree("work/repo")
    files = {rel.as_posix() for _, rel in backup._iter_backup_files(tmp_path / "home", tmp_path / "out.zip")}
    assert "work/repo/README" in files


def test_full_backup_lists_skipped_checkouts_and_warns_about_unsaved_work(make_tree, tmp_path, monkeypatch, capsys):
    (make_tree("work/repo") / "notes.txt").write_text("n")
    make_tree("work/shipped")
    make_tree("plugins/some-plugin")
    home = tmp_path / "home"
    (home / "config.yaml").write_text("{}")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    output = tmp_path / "out.zip"
    assert backup.run_backup(Namespace(output=str(output), keep=0))
    with zipfile.ZipFile(output) as archive:
        names = archive.namelist()
    assert not any(n.startswith("work/") for n in names)
    assert "plugins/some-plugin/README" in names and "config.yaml" in names
    out = capsys.readouterr().out
    assert "Skipped 2 git checkout(s) with a GitHub remote" in out
    assert f"    work/repo/  {GITHUB} main@" in out and f"    work/shipped/  {GITHUB} main@" in out
    assert "WARNING: 1 skipped checkout(s) hold work not on GitHub" in out
    assert "work/repo/  not backed up: 1 local changes / 0 unpushed commits" in out
    assert "work/shipped/  not backed up" not in out
