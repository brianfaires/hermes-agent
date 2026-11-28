"""CLI passes only the exact selected read scope to the native owner."""
import argparse
import json

import pytest


@pytest.mark.parametrize('args,expected', [
    (['principal-inspect', 'ops/example'], {'operation': 'principal-inspect', 'skill': 'ops/example'}),
    (['enroll-inspect', 'ops/example', 'challenge'],
     {'operation': 'enroll-inspect', 'skill': 'ops/example', 'identifier': 'challenge'}),
    (['receipts', 'ops/example', '0' * 64],
     {'operation': 'receipts', 'skill': 'ops/example', 'digest': '0' * 64}),
])
def test_cli_readback_uses_native_closed_request(monkeypatch, capsys, args, expected):
    from hermes_cli import locked_skill_cli
    parser = argparse.ArgumentParser()
    locked_skill_cli.build_parser(parser.add_subparsers(dest='action'))
    parsed = parser.parse_args(['proposal', *args])
    async def request(params):
        assert params == expected
        return {'result': {'readback_only': True}}
    monkeypatch.setattr(locked_skill_cli, '_request', request)
    assert locked_skill_cli.command(parsed) == 0
    assert json.loads(capsys.readouterr().out) == {'readback_only': True}
