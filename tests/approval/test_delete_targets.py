"""What a flagged delete is said to delete (``approval/delete_targets.py``): full paths only when the text settles
them, everything else as written and unresolved, never a guess and never more than the masked command shows."""
import os
import time

import pytest

from approval import delete_targets
from approval.delete_targets import delete_summary, running_in


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A folder to run in, with HOME beside it; both free of symlinks."""
    root = tmp_path.resolve()
    (root / "work" / "sub").mkdir(parents=True)
    (root / "home").mkdir()
    monkeypatch.setattr(delete_targets, "_command_env", lambda: {"HOME": str(root / "home"), "TMPDIR": "/gateway/tmp"})
    return root


def _summary(command, box, env_type="local", cwd=None):
    with running_in(command, cwd or str(box / "work"), env_type):
        return delete_summary(command, "recursive delete")


def _named(command, box, **where):
    """``path`` for a resolved target, ``?text`` for an unresolved one; paths relative to the box."""
    return [("" if target.resolved else "?") + target.text.replace(f"{box}/", "") for target in _summary(command, box, **where).targets]


@pytest.mark.parametrize(("command", "named"), [
    ("rm -rf /srv/a b 'c d'", ["/srv/a", "work/b", "work/c d"]),
    ("rm build/ -rf; rmdir old", ["work/build", "work/old"]),
    ("echo start\ncd sub\nmake \\\n  all\nrm -rf out \\\n  ../dist\necho 'rm -rf /not-this'", ["work/sub/out", "work/dist"]),
    ("rm -rf -- -x", ["work/-x"]),
    ("rm -rf ~/x \"$HOME/y\"", ["home/x", "home/y"]),
    ("D=/srv/x; rm -rf \"$D/y\" \"${D}\"", ["/srv/x/y", "/srv/x"]),
    ("D=; rm -rf \"$D/\"", ["/"]),
    ("RM='rm -rf'; $RM /srv/x", ["/srv/x"]),
    ("for d in /srv/a \"$HOME/b\"; do rm -rf \"$d/x\"; done", ["/srv/a/x", "home/b/x"]),
    ("sudo rm -rf /srv/x && (cd sub && rm -rf y); rm -rf z", ["/srv/x", "work/sub/y", "work/z"]),
    ("bash -c 'cd sub && rm -rf q'", ["work/sub/q"]),
    ("bash <<'EOF'\ncd sub\nrm -rf q\nEOF", ["work/sub/q"]),
    ("cd /gone && rm -rf x", ["/gone/x"]),
    ("cd /gone || exit 1\nrm -rf x", ["/gone/x"]),
    ("git rm -r old && git -C /srv/repo rm -r older", ["work/old", "/srv/repo/older"]),
    ("f() { rm -rf /srv/x; }; f", ["/srv/x"]),
    ("git clean -fdxe .env; git clean -xfde keep sub; git clean -fdxenode", ["work", "work/sub"]),
    ("shred -un 3 secret.key", ["work/secret.key"]),
    ("set -e\ncd sub\nrm -rf x", ["work/sub/x"]),
    ("SUDO=''; $SUDO rm data.db; function f { rm -rf y; }; f", ["work/data.db", "work/y"]),
])
def test_a_path_the_text_settles_is_given_in_full(box, command, named):
    assert _named(command, box) == named


@pytest.mark.parametrize(("command", "named"), [
    ("rm -rf $BUILD/out *.pyc 'sub/'*", ["?$BUILD/out", "?*.pyc", "?sub/*"]),
    ("rm -rf $TMPDIR/x", ["?$TMPDIR/x"]),  # the gateway's own value is not the terminal's
    ("rm -rf $(pwd)/x \"$(mktemp -d)\" `ls`", ["?$(pwd)/x", "?$(mktemp -d)", "?$(ls)"]),
    ("rm -rf /srv/{a,b}", ["?/srv/{a,b}"]),
    ("rm -rf ~root/x \"~/y\"", ["?~root/x", "?~/y"]),
    ("cd /gone; rm -rf x", ["?x"]),  # a failed cd leaves it in the first folder
    ("make && cd sub; rm -rf x", ["?x"]),
    ("false && D=/srv/x\nrm -rf \"$D/y\"", ["?$D/y"]),
    ("test -d a || D=/srv/x; rm -rf $D", ["?$D"]),
    ("if test a; then D=/srv/a; else D=/srv/b; fi; rm -rf $D", ["?$D"]),
    ("D=/srv/x; read -r D < f; rm -rf $D", ["?$D"]),
    ("D=/srv/a; clean() { rm -rf $D; }; D=/srv/b; clean", ["?$D"]),
    ("clean() { rm -rf \"$1\" out; }; cd sub; clean /srv/x", ["?$1", "?out"]),
    ("D='/srv/a /srv/b'; rm -rf $D", ["?/srv/a /srv/b"]),  # one word or two
    ("T=$SCRATCH/t; S=$(mktemp -d); rm -rf $T \"$S/x\"", ["?$SCRATCH/t", "?$(mktemp -d)/x"]),
    ("D=/srv/x; rm -rf '$D'", ["?$D"]),
    ("# it's fine\nD=/srv/x\nrm -rf \\$D", ["?$D"]),
    ("D=/srv/x; bash -c 'rm -rf $D'", ["?$D"]),  # not exported, so empty there
    ("while read -r f; do rm -rf \"$f\"; done < list", ["?$f"]),
    ("(D=/srv/x); rm -rf $D", ["?$D"]),
    ("trap 'rm -rf x' EXIT; cd sub", ["?x"]),
    ("eval \"cd sub\"; rm -rf x", ["?x"]),
    ("D=/a; eval D=/b; rm -rf $D", ["?$D"]),
    ("f()\n{\n rm -rf x\n}\ncd sub; f", ["?x"]),
    ("f() ( rm -rf x ); cd sub; f", ["?x"]),
    ("HOME=/tmp/h bash -c 'rm -rf ~/x'", ["?~/x"]),
    ("sudo -u bob sh -c 'rm -rf ~/x'", ["?~/x"]),
    ("env -C sub sh -c 'rm -rf x'", ["?x"]),
    ("sudo -i bash -c 'rm -rf x'", ["?x"]),
    ("ln -s /etc lnk && rm -rf lnk/ssl", ["?lnk/ssl"]),
    ("git clean -fdx :/", ["?git clean -fdx :/"]),
    ("find . -name x -exec sh -c 'rm -rf /etc/y' ';'", ["?find . -name x -exec sh -c rm -rf /etc/y ;"]),
    ("set -e; cd gone || true; rm -rf x", ["?x"]),
    ("set -e; cd gone && make; rm -rf x", ["?x"]),
    ("env -Csub rm -rf y", ["?env -Csub rm -rf y"]),
    ("env -C /srv rm -rf y", ["?env -C /srv rm -rf y"]),
    ("git --work-tree /srv --git-dir=/g rm -r y", ["?git --work-tree /srv --git-dir=/g rm -r y"]),
    ("for i in 1 2; do rm -rf \"$HOME\"; HOME=/srv; done", ["?$HOME"]),
])
def test_a_path_only_the_run_settles_is_as_written(box, command, named):
    assert _named(command, box) == named


@pytest.mark.parametrize(("command", "named"), [
    ("ssh web 'rm -rf /data'", ["?ssh web rm -rf /data"]),
    ("find /srv -name y -print0 | xargs -0 rm -rf", ["?find /srv -name y -print0 | xargs -0 rm -rf"]),
    ("ls | xargs rm", ["?ls | xargs rm"]),
    ("echo 'rm -rf /srv/x' | bash", ["?echo rm -rf /srv/x"]),
    ("{\necho 'rm -rf /srv/x'\n} | bash", ["?echo rm -rf /srv/x"]),
    ("bash -c \"$(echo rm -rf /srv/x)\"", ["?echo rm -rf /srv/x"]),
    ("echo 'rm -rf /srv/x' > go.sh; bash go.sh", ["?echo rm -rf /srv/x"]),
    ("cat > go.sh <<'EOF'\nrm -rf /srv/x\nEOF\nbash go.sh", ["?rm -rf /srv/x"]),
    ("python3 - <<'PY'\nimport shutil\nshutil.rmtree(path)\nPY\nrm -rf /srv/x", ["?shutil.rmtree(path)", "/srv/x"]),
    ("rm -rf 'un\"closed", ["?rm -rf 'un\"closed"]),
    ("CMD='rm -rf /srv/x'; run \"$CMD\"", ["?CMD=rm -rf /srv/x"]),
    ("CMD='rm -rf /srv/x'; rm -rf y; ssh h \"$CMD\"", ["work/y", "?CMD=rm -rf /srv/x"]),
    ("rm -rf y && docker exec db rm dump.sql", ["work/y", "?docker exec db rm dump.sql"]),
    ("rm -rf y; su root -c 'rm data'", ["work/y", "?su root -c rm data"]),
    ("rm -rf y; env -S 'rm data.db'", ["work/y", "?env -S rm data.db"]),
    ("rm -rf y; python3 -c \"import os; os.remove('a')\"", ["work/y", "?import os; os.remove('a')"]),
    ("cat <<'EOF' > c.sh\nrm data.db\nEOF\nsh c.sh", ["?rm data.db"]),
    ("rm -rf y; ssh prod <<'EOF'\nrm dump.sql\nEOF", ["work/y", "?rm dump.sql"]),
    ("grep -rn 'rm -rf' src; docker exec -i db sh <<'EOF'\nrm dump.sql\nEOF", ["?rm dump.sql"]),
    ("rm -rf y; python3 -c \"import os; os.system('rm a.db')\"", ["work/y", "?import os; os.system('rm a.db')"]),
    ("python3 <<'EOF'\nsubprocess.run(['rm', '-f', 'a.db'])\nEOF", ["?subprocess.run(['rm', '-f', 'a.db'])"]),
    ("rm -rf y; node -e \"require('fs').rmSync('a')\"", ["work/y", "?require('fs').rmSync('a')"]),
    ("CMD='rm dump.sql'; rm -rf y; ssh h \"$CMD\"", ["work/y", "?CMD=rm dump.sql"]),
    ("git submodule foreach 'rm -rf x'", ["?git submodule foreach rm -rf x"]),
    ("git rebase -x 'rm -rf x' main", ["?git rebase -x rm -rf x main"]),
    ("awk '{system(\"rm -rf \" $1)}' dirs", ["?awk {system(\"rm -rf \" $1)} dirs"]),
    ("echo 'rm -rf /srv/x' | tee go.sh; bash go.sh", ["?echo rm -rf /srv/x"]),
    ("cat <<EOF\nnote $(rm -rf /srv/x)\nEOF", ["?note $(rm -rf /srv/x)"]),
    ("grep 'rm -rf' log; flock l rm data.db  # was rm -rf data", ["?flock l rm data.db"]),
])
def test_a_delete_handed_to_something_else_is_shown_whole(box, command, named):
    assert _named(command, box) == named


@pytest.mark.parametrize(("command", "text", "detail"), [
    ("find /srv/logs -name '*.log' -mtime +7 -delete", "/srv/logs", "-name *.log -mtime +7"),
    ("find /srv/logs -type d \\( -name a -o -name b \\) -exec rm -rf {} \\;", "/srv/logs", "-type d ( -name a -o -name b )"),
    ("find /srv/logs -delete", "/srv/logs", ""),
])
def test_find_names_where_it_looks_and_what_it_matches(box, command, text, detail):
    (target,) = _summary(command, box).targets
    assert (target.text, target.resolved, target.detail) == (text, True, detail)
    assert bool(target.note) == bool(detail)


@pytest.mark.parametrize(("command", "note", "detail"), [
    ("rm -rf *.pyc", "in", "{work}"),
    ("cd $SCRATCH/t && rm -rf x", "after cd", "$SCRATCH/t"),
    ("rm -rf $SCRATCH", "", ""),
])
def test_an_unresolved_path_says_where_it_is(box, command, note, detail):
    (target,) = _summary(command, box).targets
    assert (target.resolved, target.note, target.detail) == (False, note, detail.format(work=box / "work"))


def test_only_paths_are_taken_from_what_the_terminal_exported(box):
    exports = box / "exports"
    exports.write_text('declare -x TMPDIR="/srv/tmp"\ndeclare -x KEY="plainfakevalue99"\ndeclare -x TWO="/srv/a /srv/b"\n'
                       'declare -x HOME="/srv/home"\ndeclare -x PGPASSWORD="/plainfakevalue99"\n')
    command = "rm -rf $TMPDIR/x /srv/$KEY $TWO ~/y /srv$PGPASSWORD"
    with running_in(command, str(box), "local", [str(box / "missing"), str(exports)]):
        targets = delete_summary(command, "recursive delete").targets
    assert [(target.text, target.resolved) for target in targets] == [
        ("/srv/tmp/x", True), ("/srv/$KEY", False), ("$TWO", False), ("/srv/home/y", True), ("/srv$PGPASSWORD", False)]


def test_git_clean_names_the_folder(box):
    (target,) = _summary("git -C /srv/repo clean -fdx", box).targets
    assert (target.text, target.resolved, target.note) == ("/srv/repo", True, "untracked files in it")


@pytest.mark.parametrize(("command", "holder"), [
    ("grep -rn 'rm -rf' docs | head -5", "grep"),
    ("find . -name '*.py' | xargs grep -n 'rm -rf'", "xargs"),
    ("git commit -m 'stop using rm -rf /x'", "git"),
    ("git rm -r --cached old", "git rm --cached"),
    ("hermes kanban comment t_1 'it ran rm -rf /x'", "hermes kanban"),
    ("cat > notes.md <<'EOF'\nrm -rf /x\nEOF", "cat"),
    ("ls # rm -rf /x", "a comment"),
])
def test_flagged_text_that_runs_nothing_is_said_to_be_text(box, command, holder):
    summary = _summary(command, box)
    assert not summary.targets and summary.only_text_of == (holder,)


def test_a_command_that_cannot_be_worked_out_is_not_called_harmless(box, monkeypatch):
    assert _summary("make clean", box) == delete_targets.DeleteSummary()
    monkeypatch.setattr(delete_targets, "_read", lambda _where: 1 / 0)
    assert _summary("rm -rf /srv/x", box) == delete_targets.DeleteSummary()


def test_another_machine_lends_nothing_from_this_one(box):
    assert _named("rm -rf ~/x /srv/y z $HOME/q", box, env_type="ssh", cwd="/remote") == ["?~/x", "/srv/y", "/remote/z", "?$HOME/q"]
    # A command whose folder nobody stated, or another command's folder.
    assert [target.resolved for target in delete_summary("rm -rf x", "recursive delete").targets] == [False]
    with running_in("ls", str(box), "local"):
        assert [target.resolved for target in delete_summary("rm -rf x", "recursive delete").targets] == [False]


@pytest.mark.platforms("posix")
def test_a_folder_reached_through_a_link_is_named_where_it_is(box):
    (box / "real").mkdir()
    os.symlink(box / "real", box / "work" / "link")
    assert _named("rm -rf link link/x", box) == ["work/link", "real/x"]
    assert _named("cd link/.. && rm -rf x; cd link && rm -rf ../y", box) == ["work/x", "y"]


@pytest.mark.parametrize("description", ["world/other-writable permissions", "SQL DROP", "docker/podman rm (container destruction)"])
def test_only_file_deletes_get_a_summary(description):
    assert delete_summary("rm -rf /srv/x", description) is None


def test_a_move_out_of_the_store_is_not_called_a_delete(box):
    finding = "delete/move/wipe Hermes home or session store"
    assert delete_summary("mv ~/.hermes/state.db /srv", finding) is None
    assert delete_summary("rm /srv/.hermes/state.db", finding).targets[0].text == "/srv/.hermes/state.db"


def test_what_the_command_masks_stays_masked(box):
    key = "ghp_" + "X" * 36
    for command in (f"export MY_TOKEN=plainfakevalue99\nrm -rf \"/srv/$MY_TOKEN/x\" /srv/{key}",
                    f"ssh -o x web 'curl --password plainfakevalue99 h; rm -rf /srv/{key}'"):
        shown = repr(_summary(command, box))
        assert "/srv/" in shown and "plainfakevalue99" not in shown and key not in shown


@pytest.mark.parametrize("command", [
    "rm -rf /tmp/a-$MY_TOKEN", "rm -rf \"/tmp/${MY_TOKEN}_x\"", "cd /tmp/d.$MY_TOKEN; rm -rf x"])
def test_a_masked_value_stays_masked_inside_a_longer_name(box, command):
    shown = repr(_summary(f"MY_TOKEN=plainfakevalue99; {command}", box))
    assert "***" in shown and "plainfakevalue99" not in shown


def test_a_long_command_is_cut_after_it_is_masked(box):
    for start in range(200, 330, 10):
        shown = _summary(f"ssh prod 'rm -rf /srv/{'a' * start}; psql postgres://admin:plainfakevalue99plain@db/prod'", box)
        assert "plainfake" not in repr(shown) and len(shown.targets[0].text) <= 301


@pytest.mark.parametrize("command", [
    "(" * 40_000 + " rm -rf x", "{ " * 4_000 + "rm -rf x", "(( " * 30_000 + "rm -rf x", "a[" * 40_000 + " rm -rf x",
    "git " * 20_000 + "rm -rf x", "A=1;" * 20_000 + "for i in 1; do rm -rf x; done", "$(" * 400 + "rm -rf x",
    "rm -rf x\n" * 2_000,
], ids=["parens", "braces", "arithmetic", "index", "git", "assignments", "substitutions", "deletes"])
def test_odd_text_is_read_in_bounded_time(box, command):
    start = time.process_time()
    _summary(command, box)
    assert time.process_time() - start < 15


def test_a_name_cannot_draw_another_line_or_hide(box):
    (target,) = _summary("rm -rf '/srv/a\n• /srv/safe\u202e'", box).targets
    assert "\n" not in target.text and "\u202e" not in target.text and "\\n" in target.text
