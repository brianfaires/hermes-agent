"""Which files a shell command writes, as read from its text (approval/shell_writes.py)."""
import os
import time

import pytest

from approval.shell_writes import written_files


def _written(command, cwd):
    return {os.path.normpath(path).removeprefix(f"{cwd}/") for path in written_files(command, str(cwd))}


@pytest.mark.parametrize("command", [
    "printf x > agents.md",
    "printf x >> ./agents.md",
    "printf x>|'agents.md'",
    "make &> agents.md",
    "make 2>agents.md",
    "(echo x)>agents.md",
    "cat > agents.md <<'EOF'\nit's text\nEOF",
    "cat <<EOF | sudo tee -a agents.md >/dev/null\nx\nEOF",
    "cp other.txt agents.md",
    "cp src/agents.md .",
    "cp -t . src/agents.md",
    "mv agents.md old.txt",
    "ln -sf other.txt agents.md",
    "ln -s src/agents.md",
    "rsync -a src/agents.md ./",
    "sed -i 's/a/b/' agents.md",
    "sed -i -e 's/a/b/' -e 's/c/d/' agents.md",
    "sed -i.bak 's/a/b/' *.md",
    "perl -pi -e 's/a/b/' agents.md",
    "touch agents.md",
    "truncate -s 0 agents.md",
    "rm -f agents.md",
    "dd if=other.txt of=agents.md",
    "curl -fsSLo agents.md https://example.com/x",
    "curl -fsSLO https://example.com/agents.md?raw=1",
    "wget https://example.com/agents.md",
    "wget -O agents.md https://example.com/x",
    "cd src && cd .. && echo x > agents.md",
    "F=agents.md; echo x > \"$F\"",
    "for f in notes.md agents.md; do echo x >> \"$f\"; done",
    "bash -c 'echo x > agents.md'",
    "bash <<'EOF'\necho x > agents.md\nEOF",
    "echo \"$(echo x | tee agents.md)\"",
    "if true; then echo x > agents.md; fi",
    "cd src; cd - >/dev/null; echo x > \"$OLDPWD/../agents.md\" 2>/dev/null; echo x > $PWD/agents.md",
    "eval 'echo x > agents.md'",
    "readonly F=agents.md; echo x > $F",
    "sort -o agents.md other.txt",
    "sed -i 's/a/b/' -E agents.md",
])
def test_ordinary_writes_are_seen(tmp_path, command):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "agents.md").write_text("x", encoding="utf-8")
    (tmp_path / "agents.md").write_text("x", encoding="utf-8")
    assert "agents.md" in _written(command, tmp_path)


@pytest.mark.parametrize("command", [
    "cat agents.md > out.txt",
    "cat < agents.md",
    "cp agents.md backup.txt",
    "scp agents.md host:/srv/agents.md",
    "sed -n '1,5p' agents.md",
    "sed -i 's/x/agents.md/' README.md",
    "perl -ne 'print if /x/' agents.md",
    "grep -n 'a > b' agents.md 2>&1",
    "git diff -- agents.md",
    "echo 'x > agents.md'",
    "grep -n '>' agents.md",
    "grep -n '>>>>>>>' agents.md",
    "test a \\> agents.md",
    "touch -r agents.md stamp",
    "rsync -a --exclude agents.md src/ sub/",
    "wget --spider https://example.com/agents.md",
    "echo x # > agents.md",
    "cat > notes.txt <<'EOF'\necho x > agents.md\nEOF",
    "gh pr create --body-file - <<'EOF'\ncp x agents.md\nEOF",
])
def test_reading_or_mentioning_a_file_is_not_a_write(tmp_path, command):
    (tmp_path / "agents.md").write_text("x", encoding="utf-8")
    assert "agents.md" not in _written(command, tmp_path)


def test_a_directory_known_only_at_run_time_keeps_the_file_name(tmp_path):
    assert any(path.endswith("/agents.md") for path in written_files('echo x > "$UNSET_DIR/agents.md"', str(tmp_path)))


def test_a_home_relative_starting_directory(tmp_path, monkeypatch):
    monkeypatch.setattr("approval.script_scan.apply_subprocess_home_env", lambda env: env.update(HOME=str(tmp_path)))
    assert written_files("cp src/agents.md .", "~") == [f"{tmp_path}/agents.md"]


def test_a_subshell_cd_ends_with_it(tmp_path):
    (tmp_path / "sub").mkdir()
    assert _written("(cd sub && echo x > in.txt); echo x > out.txt", tmp_path) == {"sub/in.txt", "out.txt"}


@pytest.mark.parametrize("unit", ["echo x > f;", "$(", "for a in b c; do ", "> ", "\"", "<<E ", "$x"])
def test_a_long_command_is_read_quickly(tmp_path, unit):
    started = time.monotonic()
    written_files(unit * (20_000 // len(unit)), str(tmp_path))
    assert time.monotonic() - started < 20
