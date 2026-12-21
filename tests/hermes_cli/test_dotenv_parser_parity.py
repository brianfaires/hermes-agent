"""``hermes_cli.dotenv_parser`` reads ``.env`` text exactly like python-dotenv, without importing it.

``hermes_cli.dotenv_grammar`` ports its grammar to the standard library so a profile secret helper can
read a settings file under any interpreter. These tests hold it to the real library: the input
cases of python-dotenv's own parser/variable suites, Hermes edge cases, and a seeded fuzz corpus
must produce identical bindings, assignments and ``${VAR}`` expansion. python-dotenv stays a test
dependency (it is still a runtime dependency elsewhere), so the import below is deliberately hard.
"""

from __future__ import annotations

import io
import os
import random
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from dotenv.main import DotEnv
from dotenv.parser import parse_stream
from dotenv.variables import Variable, parse_variables

from hermes_cli import dotenv_grammar, dotenv_parser

REPO_ROOT = Path(__file__).resolve().parents[2]

# Inputs of python-dotenv's tests/test_parser.py (1.x), verbatim.
UPSTREAM_PARSER_INPUTS = [
    "", "a=b", "'a'=b", "[=b", " a = b ", "export a=b", " export 'a'=b", "# a=b", "a=b#c",
    "a=b #c", "a=b\t#c", "a= #b", "a=  # b", "a=#b", "a=# # comment", "a=\t#c", "a= #c\nd=e",
    "a=b c", "a=b\tc", "a=b  c", "a=b\xa0 c", "a=b c ", "a='b c '", 'a="b c "',
    "export export_a=1", "export port=8000", 'a="b\nc"', "a='b\nc'", 'a="b\\nc"', "a='b\\nc'",
    'a="b\\"c"', "a='b\\'c'", "a='b\\\\c'", 'a="b\\\\c"', "a='b\\\\'\nc='d'", 'a="b\\\\"\nc="d"',
    "a='b\\\\\\'c'", "a=à", 'a="à"', "no_value_var", "a: b", "a: b\r\nc=d", "a: b\r\nc=d\r\ne: f",
    "a=b\nc=d", "a=b\rc=d", "a=b\r\nc=d", "a=\nb=c", "\n\n", "a=b\n\n", "a=b\n\nc=d", 'a="\nb=c',
    '# comment\na="b\nc"\nd=e\n', "a=b\n# comment 1", "# comment 1\n# comment 2",
    'uglyKey[%$="S3cr3t_P4ssw#rD" #\na=b', "\ufeffa=b", "\ufeffa=b\nc=d",
]

# Inputs of python-dotenv's tests/test_variables.py, verbatim.
UPSTREAM_VARIABLE_INPUTS = ["", "a", "${a}", "${a:-b}", "${a}${b}", "a${b}c${d}e"]

HERMES_CASES = [
    "export KEY=value\nexport\tTAB=1\nexportX=2\nexport =3\n",
    "A=1\r\nB='two'\r\nC=\"th\\tree\"\r\n# c\r\n\r\nD\r\n",
    "PEM=\"-----BEGIN-----\nline1\nline2\n-----END-----\"\nNEXT=ok\n",
    "A='unterminated\nB=still\n",
    'A="unterminated\nB=still\n',
    "A=\"esc \\a\\b\\f\\n\\r\\t\\v\\\\ \\' \\\" \\x\"\nB='esc \\a \\' \\\\ \\n'\n",
    "  \t indented=1\n\t# indented comment\n",
    "KEY = spaced value   # trailing comment\nURL=http://h/#frag\nHASH=a#b # c\n",
    "'quoted key'=v\n''=empty\n'a\nb'=x\n",
    "=novalue\n==\n#=\n'=\n",
    "A=${B}\nC=${D:-dflt}\nE=${F:-}\nG=${:-x}\nH=${I:J}\nK=$L\nM=${N\nO=${P:-${Q}}\n",
    "BOM=1\n\ufeffNOT_FIRST=2\n",
    "café=1\nκλειδί=τιμή\n",
    "A=1 \\\nB=2\n",
    "A=\"x\"trailing\nB='y' # ok\nC=\"z\"   \n",
    "A=b\x0bc\nD=e\x0cf\n\x1cG=h\n",
    "\r\rA=1\r",
    "export",
    "export ",
    "#",
    "'",
    '"',
    "A",
    "A=",
    "A='",
    " ",
]

_FUZZ_TOKENS = [
    "A", "b", "KEY", "_x", "1", "é", "export", "export ", " ", "  ", "\t", "\xa0", "=", "==", "#",
    " #", "'", '"', "\\", "\\'", '\\"', "\\n", "\\\\", "\n", "\r", "\r\n", "$", "${", "}", ":-",
    "${A}", "${A:-d}", "${:-}", "${B:C}", ":", "[", "\ufeff",
    # Whitespace that is not a line break, where the space rules for keys, comments and values differ.
    "\x0b", "\x0c", "\x1c", "\x1f", "\x85", "\u2028", "\u3000",
    # Escapes ``unicode-escape`` would expand if the quoting rules let them through.
    "\\x41", "\\u0041", "\\N{BULLET}",
]


def _fuzz_corpus(count: int = 3000, seed: int = 20261218) -> list[str]:
    rng = random.Random(seed)
    return ["".join(rng.choice(_FUZZ_TOKENS) for _ in range(rng.randint(1, 18))) for _ in range(count)]


CORPUS = UPSTREAM_PARSER_INPUTS + UPSTREAM_VARIABLE_INPUTS + HERMES_CASES + _fuzz_corpus()


def _upstream_bindings(text: str) -> list[tuple]:
    return [(b.key, b.value, (b.original.string, b.original.line), b.error) for b in parse_stream(io.StringIO(text))]


def _ours_bindings(text: str) -> list[tuple]:
    return [
        (b.key, b.value, (b.original.string, b.original.line), b.error)
        for b in dotenv_parser.parse_dotenv_bindings_text(text)
    ]


@pytest.mark.parametrize("text", UPSTREAM_PARSER_INPUTS + HERMES_CASES)
def test_bindings_match_python_dotenv(text):
    assert _ours_bindings(text) == _upstream_bindings(text)


@pytest.mark.parametrize("text", UPSTREAM_PARSER_INPUTS + HERMES_CASES)
def test_assignments_match_python_dotenv(text):
    expected = list(DotEnv(dotenv_path=None, stream=io.StringIO(text), interpolate=False).parse())
    assert dotenv_parser.parse_dotenv_text(text) == expected


def test_fuzz_corpus_matches_python_dotenv():
    mismatches = [text for text in _fuzz_corpus() if _ours_bindings(text) != _upstream_bindings(text)]
    assert mismatches == []


LOOKUPS = [
    {},
    {"a": "A", "b": "B", "d": "D", "A": "x", "B": "", "": "blank"},
    {"a": None, "A": None, "b": "B"},
]


@pytest.mark.parametrize("lookup", LOOKUPS)
def test_expansion_matches_python_dotenv(lookup):
    values = [value for text in CORPUS for value in (b.value for b in parse_stream(io.StringIO(text))) if value is not None]
    values += UPSTREAM_VARIABLE_INPUTS
    for value in values:
        expected = "".join(atom.resolve(lookup) for atom in parse_variables(value))
        assert dotenv_grammar.expand(value, lookup) == expected, value


def test_outside_env_reads_names_match_python_dotenv_variables():
    values = [value for text in CORPUS for value in (b.value for b in parse_stream(io.StringIO(text))) if value is not None]
    for value in values:
        expected = {atom.name for atom in parse_variables(value) if isinstance(atom, Variable)}
        assert dotenv_parser.outside_env_reads([("K", value)])["K"] == expected, value


def test_unparsable_statement_is_logged_by_line_without_content(caplog):
    with caplog.at_level("WARNING", logger="hermes_cli.dotenv_grammar"):
        assert dotenv_parser.parse_dotenv_text("A=1\nB='secret-ish\nC=3\n") == [("A", "1"), ("C", "3")]
    assert [r.getMessage() for r in caplog.records] == ["dotenv could not parse statement starting at line 2"]


def test_settings_reader_runs_without_python_dotenv(tmp_path):
    """The profile secret helper path imports and parses with python-dotenv unimportable."""
    env_file = tmp_path / ".env"
    env_file.write_bytes(b"\xef\xbb\xbfexport TOKEN='abc'\nREF=${TOKEN}\nBARE\nPEM=\"l1\nl2\"\n")
    probe = textwrap.dedent(
        """
        import sys
        sys.modules["dotenv"] = None  # any `import dotenv...` now raises ImportError
        sys.path.insert(0, sys.argv[1])
        from pathlib import Path
        from agent.secret_scope import load_env_file
        from hermes_cli import dotenv_parser
        env = Path(sys.argv[2])
        assert load_env_file(env) == {"TOKEN": "abc", "REF": "${TOKEN}", "PEM": "l1\\nl2"}, load_env_file(env)
        assert dotenv_parser.load_dotenv_dict(env, lookup_env={}) == {"TOKEN": "abc", "REF": "abc", "PEM": "l1\\nl2"}
        assert dotenv_parser.dotenv_assigned(env.read_bytes()) == ["TOKEN", "REF", "BARE", "PEM"]
        assert dotenv_parser.dotenv_multiline(env.read_bytes())
        assert not any(name == "dotenv" or name.startswith("dotenv.") for name, mod in sys.modules.items() if mod)
        print("ok")
        """
    )
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME")}
    env["HERMES_HOME"] = str(tmp_path / "home")
    done = subprocess.run(
        [sys.executable, "-I", "-c", probe, str(REPO_ROOT), str(env_file)],
        capture_output=True, text=True, timeout=120, env=env, cwd=tmp_path, check=False,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "ok"
