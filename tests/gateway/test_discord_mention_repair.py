"""Outbound repair of a plain "@Alias" into a real Discord mention (``discord.mention_repair``).

A model that types "@Sunny" instead of the mention token posts plain text, and a bot that wakes only
on a real mention never sees it. These tests pin the detector (masking, word boundaries,
idempotence), the thread-origin gate (parent channel + starter author, cached, fail closed), fail-open
on a helper bug, and both send paths: the live adapter's ``send()`` (repair before chunking) and the
out-of-process REST sender, plus the live config reload that is the feature's rollback.
"""

import asyncio
import json
import logging
import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import hermes_yaml as yaml
import pytest

from gateway.config import Platform, PlatformConfig, load_gateway_config
from plugins.platforms.discord import mention_repair
from plugins.platforms.discord.adapter import DiscordAdapter, _remember_channel_is_forum, _standalone_send
from plugins.platforms.discord.mention_repair import (
    ThreadOrigin, parse_rules, repair_mentions, rewrite,
)

SUNNY = "222222222222222222"
INBOX = "333333333333333333"
THREAD = "444444444444444444"
TOKEN = f"<@{SUNNY}>"
RULES = [{"alias": "Sunny", "user_id": SUNNY, "parent_channels": [INBOX], "thread_starters": [SUNNY]}]
RULE = parse_rules(RULES)[0]


@pytest.fixture(autouse=True)
def _fresh_cache():
    mention_repair._origin_cache.clear()
    yield
    mention_repair._origin_cache.clear()


def _lookup(origin):
    return AsyncMock(return_value=origin)


SUNNY_THREAD = ThreadOrigin(INBOX, SUNNY)


# --- detector ---------------------------------------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    ("@Sunny please look", f"{TOKEN} please look"),
    ("ping @sunny and @SUNNY", f"ping {TOKEN} and {TOKEN}"),
    ("over to @Sunny's queue", f"over to {TOKEN}'s queue"),
    ("@Sunny, done.", f"{TOKEN}, done."),
    ("(@Sunny)", f"({TOKEN})"),
    ('she said "@Sunny" in prose', f'she said "{TOKEN}" in prose'),
])
def test_plain_tags_are_rewritten(text, expected):
    assert rewrite(text, RULE) == (expected, expected.count(TOKEN))


@pytest.mark.parametrize("text", [
    "@Sunnyside is a place",
    "@sunny-bot is another bot",
    "mail a@sunny.example",
    "see https://example.com/@sunny",
    "already <@sunny literal",
    "escaped \\@Sunny stays",
    "@@Sunny doubled",
    "no tag at all",
])
def test_lookalikes_are_left_alone(text):
    assert rewrite(text, RULE) == (text, 0)


@pytest.mark.parametrize("text", [
    "```\n@Sunny in a fence\n```",
    "```py\nunclosed fence @Sunny",
    "inline `@Sunny` code",
    "double ``a ` @Sunny`` code",
    "> @Sunny quoted line",
    "  > @Sunny indented quote",
    "intro\n>>> block quote\n@Sunny is still quoted",
])
def test_code_and_quotes_are_masked(text):
    assert rewrite(text, RULE) == (text, 0)


def test_masking_is_per_span_not_per_message():
    text = "> @Sunny quoted\n`@Sunny`\n```\n@Sunny\n```\nreal @Sunny here"
    repaired, count = rewrite(text, RULE)
    assert count == 1
    assert repaired.endswith(f"real {TOKEN} here")
    assert repaired.count("@Sunny") == 3


@pytest.mark.parametrize("token", [TOKEN, f"<@!{SUNNY}>"])
def test_an_already_tagged_message_is_untouched(token):
    text = f"{token} and also @Sunny"
    assert rewrite(text, RULE) == (text, 0)


def test_incomplete_rules_are_ignored(caplog):
    with caplog.at_level(logging.WARNING):
        assert parse_rules([{"alias": "Sunny", "user_id": SUNNY, "parent_channels": [INBOX]}]) == ()
        assert parse_rules([{"alias": "Sunny", "user_id": "not-an-id", "parent_channels": [INBOX],
                             "thread_starters": [SUNNY]}]) == ()
    assert "ignoring a rule" in caplog.text
    assert parse_rules(None) == () and parse_rules([]) == ()


# --- thread-origin gate -----------------------------------------------------------------------

def test_repairs_in_a_sunny_started_inbox_thread_and_logs_no_body(caplog):
    lookup = _lookup(SUNNY_THREAD)
    with caplog.at_level(logging.INFO, logger="plugins.platforms.discord.mention_repair"):
        out = asyncio.run(repair_mentions("@Sunny secret-body-words", lambda: RULES, THREAD, lookup))
    assert out == f"{TOKEN} secret-body-words"
    assert THREAD in caplog.text and "rewrote 1 plain @Sunny" in caplog.text
    assert "secret-body-words" not in caplog.text


@pytest.mark.parametrize("origin, reason", [
    (ThreadOrigin("999", SUNNY), "parent is not a configured channel"),
    (ThreadOrigin(INBOX, "555555555555555555"), "starter is not a configured author"),
    (ThreadOrigin(INBOX, None), "starter is not a configured author"),
    (ThreadOrigin(None, None), "not a thread"),
    (None, "lookup failed"),
])
def test_other_destinations_are_left_unchanged(origin, reason, caplog):
    with caplog.at_level(logging.INFO, logger="plugins.platforms.discord.mention_repair"):
        out = asyncio.run(repair_mentions("@Sunny hi", lambda: RULES, THREAD, _lookup(origin)))
    assert out == "@Sunny hi"
    assert reason in caplog.text


def test_origin_is_cached_but_a_failed_lookup_is_retried():
    ok = _lookup(SUNNY_THREAD)
    for _ in range(2):
        asyncio.run(repair_mentions("@Sunny", lambda: RULES, THREAD, ok))
    assert ok.await_count == 1
    failing = _lookup(None)
    for _ in range(2):
        asyncio.run(repair_mentions("@Sunny", lambda: RULES, "42", failing))
    assert failing.await_count == 2


def test_no_lookup_without_a_rule_or_a_plain_tag():
    lookup = _lookup(SUNNY_THREAD)
    assert asyncio.run(repair_mentions("@Sunny", lambda: None, THREAD, lookup)) == "@Sunny"
    assert asyncio.run(repair_mentions("no tag here", lambda: RULES, THREAD, lookup)) == "no tag here"
    assert asyncio.run(repair_mentions(f"{TOKEN} hi @Sunny", lambda: RULES, THREAD, lookup)) == f"{TOKEN} hi @Sunny"
    lookup.assert_not_awaited()


def test_a_helper_bug_fails_open(caplog):
    lookup = AsyncMock(side_effect=RuntimeError("boom"))
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(repair_mentions("@Sunny hi", lambda: RULES, THREAD, lookup)) == "@Sunny hi"
    assert "sending the text unchanged" in caplog.text


def test_a_failing_config_read_fails_open(caplog):
    def broken_reload():
        raise OSError("config.yaml unreadable")
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(repair_mentions("@Sunny hi", broken_reload, THREAD, _lookup(SUNNY_THREAD))) == "@Sunny hi"
    assert "sending the text unchanged" in caplog.text


def test_max_len_refuses_a_repair_that_would_overflow_a_chunk():
    text = "x" * 1990 + " @Sunny"
    assert asyncio.run(repair_mentions(text, lambda: RULES, THREAD, _lookup(SUNNY_THREAD), max_len=2000)) == text


# --- live adapter send() ----------------------------------------------------------------------

def _thread_adapter(extra, *, starter_author=SUNNY, fetch_error=None):
    adapter = DiscordAdapter(PlatformConfig(enabled=True, token="***", extra=extra))
    sent = []

    async def fake_send(*, content, reference=None):
        sent.append(content)
        return SimpleNamespace(id=1000 + len(sent))

    starter = SimpleNamespace(author=SimpleNamespace(id=int(starter_author)))
    parent = SimpleNamespace(id=int(INBOX), fetch_message=AsyncMock(return_value=starter, side_effect=fetch_error))
    thread = SimpleNamespace(id=int(THREAD), parent_id=int(INBOX), parent=parent, starter_message=None,
                             send=fake_send)
    adapter._client = SimpleNamespace(get_channel=lambda _cid: thread, fetch_channel=AsyncMock())
    return adapter, sent, parent


def test_send_repairs_before_chunking_so_a_token_is_never_split():
    adapter, sent, parent = _thread_adapter({"mention_repair": RULES})
    text = "a" * 1995 + " @Sunny tail"  # fits before the repair, overflows after it
    result = asyncio.run(adapter.send(THREAD, text))
    assert result.success
    assert len(sent) == 2 and all(len(chunk) <= 2000 for chunk in sent)
    assert sum(chunk.count(TOKEN) for chunk in sent) == 1
    assert "@Sunny" not in "".join(sent)
    parent.fetch_message.assert_awaited_once_with(int(THREAD))


def test_send_with_thread_metadata_repairs_in_the_thread():
    adapter, sent, _ = _thread_adapter({"mention_repair": RULES})
    assert asyncio.run(adapter.send(INBOX, "@Sunny hi", metadata={"thread_id": THREAD})).success
    assert sent == [f"{TOKEN} hi"]


@pytest.mark.parametrize("kwargs", [
    {"starter_author": "555555555555555555"},
    {"fetch_error": type("NotFound", (Exception,), {"status": 404})()},
    {"fetch_error": RuntimeError("forbidden")},
])
def test_send_leaves_other_threads_alone(kwargs):
    adapter, sent, _ = _thread_adapter({"mention_repair": RULES}, **kwargs)
    assert asyncio.run(adapter.send(THREAD, "@Sunny hi")).success
    assert sent == ["@Sunny hi"]


def test_send_without_the_key_is_byte_for_byte():
    adapter, sent, parent = _thread_adapter({})
    assert asyncio.run(adapter.send(THREAD, "@Sunny hi")).success
    assert sent == ["@Sunny hi"]
    parent.fetch_message.assert_not_awaited()


def test_send_to_a_pasted_thread_link_repairs_on_the_resolved_channel_id():
    """_resolve_channel accepts a channel link (cron ``discord:<link>``); the starter lookup keys on
    the resolved channel id, not on the link text."""
    adapter, sent, parent = _thread_adapter({"mention_repair": RULES})
    link = f"https://discord.com/channels/1/{THREAD}"
    assert asyncio.run(adapter.send(link, "@Sunny hi")).success
    assert sent == [f"{TOKEN} hi"]
    parent.fetch_message.assert_awaited_once_with(int(THREAD))


def test_send_leaves_code_blocks_untouched():
    adapter, sent, _ = _thread_adapter({"mention_repair": RULES})
    text = "```\n@Sunny in code\n```\nand `@Sunny` inline, then @Sunny"
    assert asyncio.run(adapter.send(THREAD, text)).success
    assert sent == [f"```\n@Sunny in code\n```\nand `@Sunny` inline, then {TOKEN}"]


_WRITES = iter(range(1, 1000))


def _write_config(home, discord_cfg):
    doc = {"platforms": {"discord": {"enabled": True}}, "discord": discord_cfg}
    path = home / "config.yaml"
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    stamp = time.time_ns() - 10_000_000_000 + next(_WRITES) * 1_000_000  # distinct settled mtimes
    os.utime(path, ns=(stamp, stamp))


def test_config_edits_reach_the_next_send_without_a_reconnect(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    _write_config(tmp_path, {"mention_repair": RULES})
    loaded = load_gateway_config().platforms[Platform.DISCORD]
    assert loaded.extra["mention_repair"] == RULES  # the YAML bridge seeds the key
    adapter, sent, _ = _thread_adapter({})
    adapter.config = loaded
    adapter._mark_live_gate_baseline()  # what connect() records

    assert asyncio.run(adapter.send(THREAD, "@Sunny one")).success
    _write_config(tmp_path, {})  # rollback: remove the key
    assert asyncio.run(adapter.send(THREAD, "@Sunny two")).success
    _write_config(tmp_path, {"mention_repair": RULES})
    assert asyncio.run(adapter.send(THREAD, "@Sunny three")).success
    assert sent == [f"{TOKEN} one", "@Sunny two", f"{TOKEN} three"]


# --- out-of-process REST sender (send_message tool, cron, `hermes send`) ----------------------

def _resp(status, data=None):
    resp = MagicMock()
    resp.status = status
    body = json.dumps(data or {}).encode()
    resp.content = MagicMock()
    resp.content.read = AsyncMock(side_effect=[body, b"", b""])
    resp.get_encoding = MagicMock(return_value="utf-8")
    resp.headers = {}
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=resp)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return ctx


def _rest_session(gets):
    """A mocked aiohttp.ClientSession: GET url-suffix -> (status, json); every POST records its json."""
    posts, got = [], []

    def get(url, **_kw):
        got.append(url)
        return _resp(*next(v for k, v in gets.items() if url.endswith(k)))

    def post(url, **kw):
        posts.append(kw.get("json"))
        return _resp(200, {"id": "m1"})

    session = MagicMock()
    session.get = MagicMock(side_effect=get)
    session.post = MagicMock(side_effect=post)
    session_ctx = MagicMock()
    session_ctx.__aenter__ = AsyncMock(return_value=session)
    session_ctx.__aexit__ = AsyncMock(return_value=False)
    return session_ctx, posts, got


def _origin_gets(starter_author=SUNNY, parent=INBOX):
    return {
        f"channels/{THREAD}": (200, {"id": THREAD, "type": 11, "parent_id": parent}),
        f"channels/{parent}/messages/{THREAD}": (200, {"id": THREAD, "author": {"id": starter_author}}),
    }


@pytest.mark.parametrize("target", [{"thread_id": THREAD}, {}])
def test_standalone_send_repairs_in_a_sunny_thread(target):
    _remember_channel_is_forum(THREAD, False)  # a thread posted to as the chat id: skip the forum probe
    session_ctx, posts, got = _rest_session(_origin_gets())
    pconfig = SimpleNamespace(token="bot-token", extra={"mention_repair": RULES})
    with patch("aiohttp.ClientSession", return_value=session_ctx):
        chat = INBOX if target else THREAD
        result = asyncio.run(_standalone_send(pconfig, chat, "@Sunny wake test", **target))
    assert result["success"] is True
    assert posts == [{"content": f"{TOKEN} wake test"}]
    assert len(got) == 2


@pytest.mark.parametrize("gets", [
    _origin_gets(starter_author="555555555555555555"),
    _origin_gets(parent="999"),
    {f"channels/{THREAD}": (403, {})},
])
def test_standalone_send_leaves_other_threads_alone(gets):
    session_ctx, posts, _ = _rest_session(gets)
    pconfig = SimpleNamespace(token="bot-token", extra={"mention_repair": RULES})
    with patch("aiohttp.ClientSession", return_value=session_ctx):
        result = asyncio.run(_standalone_send(pconfig, INBOX, "@Sunny hi", thread_id=THREAD))
    assert result["success"] is True
    assert posts == [{"content": "@Sunny hi"}]


def test_standalone_send_without_the_key_makes_no_lookup():
    session_ctx, posts, got = _rest_session(_origin_gets())
    with patch("aiohttp.ClientSession", return_value=session_ctx):
        asyncio.run(_standalone_send(SimpleNamespace(token="bot-token", extra={}), INBOX, "@Sunny hi",
                                     thread_id=THREAD))
    assert posts == [{"content": "@Sunny hi"}] and got == []
