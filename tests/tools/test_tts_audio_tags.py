"""Offline contracts for the accepted am-brief expressive-speech candidate."""

import asyncio
import json
import logging
import re
from contextlib import contextmanager, nullcontext
from pathlib import Path

import httpx
import pytest

from cron.execution_identity import enter_cron_execution, exit_cron_execution
from tools import tts_tool
from tools.registry import registry


@contextmanager
def occurrence(execution="execution-1", job="ded454c362a1", source="builtin", instant="2026-11-23T08:00:00Z"):
    token = enter_cron_execution(
        {"id": job, "name": "daily-deliver-morning-brief"}, execution,
        {"source": source, "scheduled_instant": instant})
    try:
        yield
    finally:
        exit_cron_execution(token)


def subscription_event(content='[{"offset":0,"cue":"curious"}]', *, status="completed"):
    return {"type": "response.completed", "response": {
        "status": status, "model": "gpt-6.1-sol", "output": [{
            "type": "message", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": content}]}]}}


def subscription_response(content='[{"offset":0,"cue":"curious"}]', *, status="completed", http_status=200):
    data = json.dumps(subscription_event(content, status=status))
    return httpx.Response(http_status, headers={"Content-Type": "text/event-stream"},
                          content=f"event: response.completed\ndata: {data}\n\n".encode())


def synthetic_credentials():
    return {"provider": "openai-codex", "auth_mode": "chatgpt",
            "base_url": "https://chatgpt.com/backend-api/codex", "api_key": "synthetic-access"}


@pytest.fixture
def pilot(monkeypatch, tmp_path):
    from agent import secret_scope
    from hermes_cli import auth_codex

    config = {"provider": "elevenlabs", "elevenlabs": {
        "voice_id": "configured-voice", "model_id": "eleven_v3", "audio_tags": {
            "mode": "normal", "recipient": {
                "provider": "openai-codex", "endpoint": "https://chatgpt.com/backend-api/codex/responses",
                "model": "gpt-6.1-sol", "credential_ref": "HERMES_CODEX_OAUTH",
                "approval_ref": "offline-test-only"}}}}
    calls, spoken, secrets, transport_options = [], [], [], []
    response = {"status": 200, "content": '[{"offset":0,"cue":"curious"}]'}

    def handle(request):
        calls.append(request)
        if "handler" in response:
            return response["handler"](request)
        return subscription_response(response["content"], http_status=response["status"])

    def transport(**kwargs):
        transport_options.append(kwargs)
        return httpx.MockTransport(handle)

    def synthesize(provider, text, path, cfg, instructions):
        spoken.append((text, provider, cfg["elevenlabs"]["voice_id"], instructions))
        Path(path).write_bytes(b"offline-audio-placeholder")

    def credentials(**kwargs):
        secrets.append(kwargs)
        return synthetic_credentials()

    from tools import tts_audio_tags

    # Deadline mechanics do not depend on the production cap; a short one keeps stall tests fast.
    monkeypatch.setattr(tts_audio_tags, "_TIMEOUT", 2.0)
    monkeypatch.setenv("HERMES_PROFILE", "default")
    monkeypatch.delenv("HERMES_PROFILE_NAME", raising=False)
    monkeypatch.setattr(tts_tool, "_load_tts_config", lambda: config)
    monkeypatch.setattr(tts_tool, "_synthesize_builtin", synthesize)
    monkeypatch.setattr(tts_tool, "_select_builtin_engine", lambda provider: (provider, None))
    monkeypatch.setattr(tts_tool, "_repair_ogg_container", lambda path: path)
    monkeypatch.setattr(tts_tool, "_session_platform", lambda: ("", False))
    monkeypatch.setattr(secret_scope, "get_secret", lambda name: None)
    monkeypatch.setattr(auth_codex, "resolve_codex_runtime_credentials", credentials)
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", transport)

    def speak(text="Hello (literal) world.", **args):
        return json.loads(registry.dispatch("text_to_speech", {
            "text": text, "output_path": str(tmp_path / "speech.mp3"), **args}))

    return config, calls, spoken, secrets, transport_options, response, speak


def test_registry_preserves_context_and_only_inserts_in_private_script(pilot):
    from tools.daemon_pool import DaemonThreadPoolExecutor
    from tools.thread_context import propagate_context_to_thread

    config, calls, spoken, secrets, options, _, speak = pilot
    with occurrence(), DaemonThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(propagate_context_to_thread(speak)).result(timeout=10)
    assert result["success"] is True
    assert result["provider"] == "elevenlabs"
    assert result["chunk_count"] == result["delivery_file_count"] == 1
    assert spoken == [("[curious] Hello (literal) world.", "elevenlabs", "configured-voice", None)]
    assert secrets == [{"read_only": True, "refresh_if_expiring": False}]
    assert len(calls) == 1
    assert str(calls[0].url) == "https://chatgpt.com/backend-api/codex/responses"
    assert calls[0].method == "POST"
    payload = json.loads(calls[0].content)
    assert payload["model"] == "gpt-6.1-sol"
    assert payload["input"] == [{"role": "user", "content": [
        {"type": "input_text", "text": "Hello (literal) world."}]}]
    assert payload["stream"] is True
    assert payload["store"] is False
    assert set(payload) == {"model", "instructions", "input", "store", "stream"}
    assert "tools" not in payload
    assert options == [{"retries": 0, "trust_env": False}]
    assert config["elevenlabs"]["voice_id"] == "configured-voice"


@pytest.mark.parametrize("mode", [None, False, "disabled", "voice_mode_only", "NORMAL", {}, "custom"])
def test_modes_fail_closed_before_credentials(pilot, mode):
    config, calls, spoken, secrets, _, _, speak = pilot
    config["elevenlabs"]["audio_tags"]["mode"] = mode
    with occurrence():
        assert speak()["success"]
    assert spoken[0][0] == "Hello (literal) world."
    assert calls == secrets == []


@pytest.mark.parametrize("case", ["missing_tags", "missing_model", "other_model", "model_alias",
                                  "other_provider", "voice_override", "multichunk", "no_headroom"])
def test_only_exact_single_builtin_render_is_eligible(pilot, case):
    config, calls, spoken, secrets, _, _, speak = pilot
    kwargs = {}
    if case == "missing_tags":  # health: allow HX011 -- one parametrized case setup per branch
        del config["elevenlabs"]["audio_tags"]
    elif case == "missing_model":
        del config["elevenlabs"]["model_id"]
    elif case in ("other_model", "model_alias"):
        config["elevenlabs"]["model_id"] = "eleven_v3 " if case == "model_alias" else "eleven_multilingual_v2"
    elif case == "other_provider":
        config["provider"] = "openai"
    elif case == "voice_override":
        kwargs["voice_id"] = "testvoice123"
    else:
        config["elevenlabs"]["max_text_length"] = 15 if case == "multichunk" else 30
    with occurrence():
        assert speak(**kwargs)["success"]
    assert calls == secrets == []
    assert all("[curious]" not in item[0] for item in spoken)
    if case == "voice_override":
        assert spoken[0][2] == "testvoice123"


def test_exact_v4_is_eligible(pilot):
    config, calls, spoken, _, _, _, speak = pilot
    config["elevenlabs"]["model_id"] = "eleven_v4"
    with occurrence():
        assert speak()["success"]
    assert len(calls) == 1
    assert spoken[0][0].startswith("[curious] ")


@pytest.mark.parametrize("case", ["absent", "direct", "external", "wrong_job", "empty_execution",
                                  "no_instant", "empty_instant", "wrong_owner", "wrong_current", "child"])
def test_trusted_provenance_required_through_registry(pilot, monkeypatch, case):
    from agent.delegation_context import delegated_child_context

    _, calls, spoken, secrets, _, _, speak = pilot
    arguments = {
        "direct": {"source": "direct"}, "external": {"source": "external"},
        "wrong_job": {"job": "another-job"}, "empty_execution": {"execution": ""},
        "no_instant": {"instant": None}, "empty_instant": {"instant": " "}}.get(case, {})
    if case == "wrong_owner":
        monkeypatch.setenv("HERMES_PROFILE", "other")
    with (nullcontext() if case == "absent" else occurrence(**arguments)):
        if case == "wrong_owner":
            monkeypatch.setenv("HERMES_PROFILE", "default")
        if case == "wrong_current":
            monkeypatch.setenv("HERMES_PROFILE", "other")
        with (delegated_child_context() if case == "child" else nullcontext()):
            assert speak()["success"]
    assert calls == secrets == []
    assert spoken[0][0] == "Hello (literal) world."


@pytest.mark.parametrize("field,value", [
    ("provider", ""), ("model", ""), ("model", " model "), ("credential_ref", ""),
    ("credential_ref", "not a secret name"), ("approval_ref", ""),
    ("endpoint", "http://annotator.invalid/chat/completions"),
    ("endpoint", "https://user:pass@annotator.invalid/chat/completions"),
    ("endpoint", "https://annotator.invalid/chat/completions?x=1"),
    ("endpoint", "https://annotator.invalid/chat/completions#anchor"),
    ("endpoint", "https://annotator.invalid/v1"),
    ("endpoint", "https://annotator.invalid:99999/chat/completions"),
])
def test_unqualified_recipient_never_reads_credentials(pilot, field, value):
    config, calls, spoken, secrets, _, _, speak = pilot
    config["elevenlabs"]["audio_tags"]["recipient"][field] = value
    with occurrence():
        assert speak()["success"]
    assert calls == secrets == []
    assert spoken[0][0] == "Hello (literal) world."


def test_missing_recipient_is_inert(pilot):
    config, calls, _, secrets, _, _, speak = pilot
    del config["elevenlabs"]["audio_tags"]["recipient"]
    with occurrence():
        assert speak()["success"]
    assert calls == secrets == []


@pytest.mark.parametrize("content", [
    "rewritten script", '{}', '[{"offset":true,"cue":"curious"}]',
    '[{"offset":1,"cue":"curious"}]', '[{"offset":-1,"cue":"curious"}]',
    '[{"offset":999,"cue":"curious"}]', '[{"offset":0,"cue":"shouts"}]',
    '[{"offset":0,"cue":"curious","text":"rewrite"}]',
    '[{"offset":0,"cue":"curious"},{"offset":0,"cue":"sighs"}]',
    '[{"offset":16,"cue":"curious"},{"offset":0,"cue":"sighs"}]',
    '[{"offset":0.0,"cue":"curious"}]', '[{"offset":0,"cue":[]}]',
    '[{"offset":1,"offset":0,"cue":"curious"}]',
    '[{"offset":0,"cue":"curious"}]' * 9,
])
def test_invalid_annotation_synthesizes_original_once(pilot, content):
    _, calls, spoken, _, _, response, speak = pilot
    response["content"] = content
    with occurrence():
        assert speak()["success"]
    assert len(calls) == len(spoken) == 1
    assert spoken[0][0] == "Hello (literal) world."


@pytest.mark.parametrize("status", [301, 302, 307, 400, 401, 429, 500, 503])
def test_http_errors_do_not_follow_redirects_or_retry(pilot, status):
    _, calls, spoken, _, _, response, speak = pilot
    response["handler"] = lambda request: httpx.Response(
        status, headers={"Location": "https://elsewhere.invalid/chat/completions"})
    with occurrence():
        assert speak()["success"]
    assert len(calls) == len(spoken) == 1
    assert spoken[0][0] == "Hello (literal) world."


@pytest.mark.parametrize("kind", ["malformed", "oversized", "truncated", "transport_error", "encoded"])
def test_raw_response_failures_are_bounded(pilot, kind):
    _, calls, spoken, _, _, response, speak = pilot

    def handle(request):
        if kind == "transport_error":
            raise httpx.ConnectError("fixture-private-body")
        if kind == "truncated":
            return subscription_response("[]", status="incomplete")
        if kind == "encoded":
            return httpx.Response(200, headers={"Content-Encoding": "unknown"}, content=b"[]")
        return httpx.Response(200, content=b"x" * (20000 if kind == "oversized" else 1))

    response["handler"] = handle
    with occurrence():
        assert speak()["success"]
    assert len(calls) == len(spoken) == 1
    assert spoken[0][0] == "Hello (literal) world."


def test_duplicate_occurrence_has_only_one_attempt_even_after_failure(pilot):
    _, calls, spoken, _, _, response, speak = pilot
    response["status"] = 503
    with occurrence():
        assert speak()["success"]
        assert speak()["success"]
    assert len(calls) == 1
    assert len(spoken) == 2
    with occurrence(execution="next-execution"):
        assert speak()["success"]
    assert len(calls) == 2


def test_synthesis_failure_never_rerenders_without_tags(pilot, monkeypatch):
    _, calls, spoken, _, _, _, speak = pilot

    def failed(provider, text, path, cfg, instructions):
        spoken.append(text)
        raise RuntimeError("offline synthesis failure")

    monkeypatch.setattr(tts_tool, "_synthesize_builtin", failed)
    with occurrence():
        assert speak()["success"] is False
    assert spoken == ["[curious] Hello (literal) world."]
    assert len(calls) == 1


@pytest.mark.parametrize("exception", [RuntimeError, ValueError, FileNotFoundError])
def test_tagged_renderer_error_keeps_private_script_out_of_result_and_logs(pilot, monkeypatch, caplog, exception):
    _, calls, spoken, _, _, _, speak = pilot

    def failed(provider, text, path, cfg, instructions):
        spoken.append(text)
        raise exception(f"vendor echoed request: {text}")

    monkeypatch.setattr(tts_tool, "_synthesize_builtin", failed)
    with occurrence():
        result = speak()
    assert result["success"] is False
    assert len(calls) == len(spoken) == 1
    assert "[curious]" not in json.dumps(result)
    assert "Hello (literal) world." not in json.dumps(result)
    assert "[curious]" not in caplog.text
    assert "Hello (literal) world." not in caplog.text


def test_ordinary_untagged_renderer_error_is_unchanged(pilot, monkeypatch):
    config, calls, _, _, _, _, speak = pilot
    config["elevenlabs"]["audio_tags"]["mode"] = "disabled"

    def failed(provider, text, path, cfg, instructions):
        raise RuntimeError("ordinary renderer error")

    monkeypatch.setattr(tts_tool, "_synthesize_builtin", failed)
    with occurrence():
        result = speak()
    assert result["success"] is False
    assert "ordinary renderer error" in result["error"]
    assert calls == []


def test_output_rejected_before_annotation(pilot):
    _, calls, spoken, secrets, _, _, speak = pilot
    with occurrence():
        assert speak(output_path="../forbidden.mp3")["success"] is False
    assert calls == spoken == secrets == []


def test_running_loop_keeps_original_without_dispatch(pilot):
    _, calls, spoken, secrets, _, _, speak = pilot

    async def run():
        with occurrence():
            assert speak()["success"]

    asyncio.run(run())
    assert calls == secrets == []
    assert spoken[0][0] == "Hello (literal) world."


def test_custom_command_renderer_is_inert(pilot, monkeypatch):
    config, calls, spoken, secrets, _, _, speak = pilot
    config["provider"] = "fixture-command"
    config["providers"] = {"fixture-command": {"type": "command", "command": "never-run", "format": "mp3"}}

    def render(text, path, provider, command_config, tts_config):
        spoken.append(text)
        Path(path).write_bytes(b"offline-audio")
        return path

    monkeypatch.setattr(tts_tool, "_generate_command_tts", render)
    with occurrence():
        assert speak()["success"]
    assert calls == secrets == []
    assert spoken == ["Hello (literal) world."]


@pytest.mark.parametrize("kind", ["missing", "unavailable"])
def test_unavailable_credentials_never_dispatches(pilot, monkeypatch, kind):
    from hermes_cli import auth_codex

    _, calls, spoken, _, _, _, speak = pilot

    def unavailable(**kwargs):
        if kind == "unavailable":
            raise RuntimeError("synthetic unavailable credentials")

    monkeypatch.setattr(auth_codex, "resolve_codex_runtime_credentials", unavailable)
    with occurrence():
        assert speak()["success"]
    assert calls == []
    assert spoken[0][0] == "Hello (literal) world."


@pytest.mark.parametrize("stage", ["before_admission", "after_admission", "after_credentials", "after_receipt"])
def test_expired_deadline_never_dispatches(pilot, monkeypatch, stage):
    from hermes_cli import auth_codex
    from tools import tts_audio_tags as tags

    _, calls, spoken, secrets, _, _, speak = pilot
    now = [100.0]
    if stage in ("before_admission", "after_admission"):
        times = iter([100.0, 103.0] if stage == "before_admission" else [100.0, 100.0, 103.0])
        monkeypatch.setattr(tags, "monotonic", lambda: next(times, 103.0))
    else:
        monkeypatch.setattr(tags, "monotonic", lambda: now[0])
    if stage == "after_credentials":
        original = auth_codex.resolve_codex_runtime_credentials

        def credentials(**kwargs):
            result = original(**kwargs)
            now[0] = 103.0
            return result

        monkeypatch.setattr(auth_codex, "resolve_codex_runtime_credentials", credentials)
    if stage == "after_receipt":
        original_open = tags.os.open

        def receipt_open(path, flags, mode=0o777, **kwargs):
            fd = original_open(path, flags, mode, **kwargs)
            if "audio-tag-attempts" in str(path):
                now[0] = 103.0
            return fd

        monkeypatch.setattr(tags.os, "open", receipt_open)
    with occurrence():
        assert speak()["success"]
    assert calls == []
    if stage in ("before_admission", "after_admission"):
        assert secrets == []
    assert spoken[0][0] == "Hello (literal) world."


@pytest.mark.parametrize("suppress_cancellation", [False, True])
def test_async_timeout_cancels_transport_and_discards_late_output(pilot, monkeypatch, suppress_cancellation):
    _, calls, spoken, _, _, _, speak = pilot
    cancelled = []

    async def waiting(request):
        calls.append(request)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            if not suppress_cancellation:
                raise
        return subscription_response()

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(waiting))
    with occurrence():
        assert speak()["success"]
        assert speak()["success"]
    assert cancelled == [True]
    assert len(calls) == 1
    assert len(spoken) == 2
    assert all(item[0] == "Hello (literal) world." for item in spoken)


def test_late_success_without_cancellation_is_discarded(pilot, monkeypatch):
    from tools import tts_audio_tags as tags

    _, calls, spoken, _, _, response, speak = pilot
    now = [100.0]
    monkeypatch.setattr(tags, "monotonic", lambda: now[0])

    def late(request):
        now[0] = 103.0
        return subscription_response()

    response["handler"] = late
    with occurrence():
        assert speak()["success"]
    assert len(calls) == 1
    assert spoken[0][0] == "Hello (literal) world."


def test_saturated_admission_does_not_queue_or_consume_execution(pilot, monkeypatch, tmp_path):
    import threading
    from tools.daemon_pool import DaemonThreadPoolExecutor

    _, calls, spoken, secrets, _, _, speak = pilot
    entered = threading.Event()
    controls = []

    async def held(request):
        calls.append(request)
        release = asyncio.Event()
        controls.append((asyncio.get_running_loop(), release))
        entered.set()
        await release.wait()
        return subscription_response()

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(held))
    with DaemonThreadPoolExecutor(max_workers=1) as pool:
        with occurrence():
            first = pool.submit(speak)
        try:
            assert entered.wait(timeout=10)
            with occurrence(execution="saturated"):
                assert speak(output_path=str(tmp_path / "second.mp3"))["success"]
            assert len(calls) == 1
            assert secrets == [{"read_only": True, "refresh_if_expiring": False}]
        finally:
            if controls:
                loop, event = controls[0]
                loop.call_soon_threadsafe(event.set)
        assert first.result(timeout=10)["success"]
    # No deferred dispatch occurs on slot release; this is a new explicit call.
    assert len(calls) == 1
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(
        lambda request: calls.append(request) or subscription_response("[]")))
    with occurrence(execution="saturated"):
        assert speak()["success"]
    assert len(calls) == 2
    assert len(spoken) == 3


def test_receipt_unavailable_fails_closed(pilot):
    from hermes_constants import get_hermes_home

    _, calls, spoken, _, _, _, speak = pilot
    directory = get_hermes_home() / "cache" / "audio-tag-attempts"
    directory.parent.mkdir(parents=True, exist_ok=True)
    directory.write_text("offline obstacle", encoding="utf-8")
    with occurrence():
        assert speak()["success"]
    assert calls == []
    assert spoken[0][0] == "Hello (literal) world."


@pytest.mark.parametrize("script,offset", [
    ("Cafe\u0301 noir (literal)", 0), ("Cafe\u0301 noir (literal)", 6),
    ("A 👨‍👩‍👧‍👦 family", 0), ("Line\r\nnext", 6),
])
def test_insertion_preserves_every_original_codepoint(pilot, script, offset):
    from tools.tts_audio_tags import annotate_single

    config, calls, _, _, _, response, _ = pilot
    response["content"] = json.dumps([{"offset": offset, "cue": "short pause"}])
    with occurrence():
        tagged = annotate_single(script, config, provider="elevenlabs", max_length=5000)
    assert tagged == script[:offset] + "[short pause] " + script[offset:]
    assert tagged[:offset].encode() + tagged[offset + 14:].encode() == script.encode()
    assert len(calls) == 1


@pytest.mark.parametrize("script,offset", [
    ("Cafe\u0301 noir", 4), ("A 👨‍👩‍👧‍👦 family", 4), ("Line\r\nnext", 5),
    ("A \u0301mark", 2), ("two words", 2),
])
def test_grapheme_and_word_splits_are_rejected(pilot, script, offset):
    from tools.tts_audio_tags import annotate_single

    config, calls, _, _, _, response, _ = pilot
    response["content"] = json.dumps([{"offset": offset, "cue": "sighs"}])
    with occurrence():
        assert annotate_single(script, config, provider="elevenlabs", max_length=5000) == script
    assert len(calls) == 1


def test_more_than_eight_cues_rejected(pilot):
    from tools.tts_audio_tags import annotate_single

    config, _, _, _, _, response, _ = pilot
    response["content"] = json.dumps([{"offset": i * 2, "cue": "curious"} for i in range(9)])
    script = "a b c d e f g h i"
    with occurrence():
        assert annotate_single(script, config, provider="elevenlabs", max_length=5000) == script


def test_visible_arguments_unchanged_and_only_normalized_script_sent(pilot, tmp_path):
    _, calls, spoken, _, _, _, _ = pilot
    args = {"text": "**Hello** (literal) world.", "output_path": str(tmp_path / "normalized.mp3")}
    before = dict(args)
    with occurrence():
        result = json.loads(registry.dispatch("text_to_speech", args))
    assert args == before
    assert result["success"]
    assert json.loads(calls[0].content)["input"][0]["content"][0]["text"] == "Hello (literal) world."
    assert spoken[0][0] == "[curious] Hello (literal) world."
    assert "[curious]" not in json.dumps(result)


def outcome_lines(caplog):
    return [r.getMessage() for r in caplog.records if r.name == "tools.tts_audio_tags"]


def test_eligible_insertion_logs_one_outcome_line_without_payload(pilot, caplog):
    _, calls, spoken, _, _, _, speak = pilot
    caplog.set_level(logging.INFO, logger="tools.tts_audio_tags")
    with occurrence():
        assert speak()["success"]
    assert spoken[0][0] == "[curious] Hello (literal) world."
    assert len(calls) == 1
    [line] = outcome_lines(caplog)
    assert re.fullmatch(r"TTS audio tags: inserted 1 cues in \d+ ms", line)
    assert "Hello" not in caplog.text and "curious" not in caplog.text
    assert "synthetic-access" not in caplog.text


@pytest.mark.parametrize("case,reason,sent", [
    ("parse", "parse", "sent"), ("http", "response", "sent"),
    ("credentials", "credentials", "not sent"), ("too_long", "too-long", "not sent"),
    ("late", "timeout", "sent"),
])
def test_eligible_fallback_logs_one_reason_line(pilot, monkeypatch, caplog, case, reason, sent):
    from tools import tts_audio_tags as tags
    from hermes_cli import auth_codex

    config, calls, spoken, _, _, response, speak = pilot
    caplog.set_level(logging.INFO, logger="tools.tts_audio_tags")
    if case == "parse":  # health: allow HX011 -- one parametrized case setup per branch
        response["content"] = '[{"offset":1,"cue":"curious"}]'
    elif case == "http":
        response["status"] = 503
    elif case == "credentials":
        monkeypatch.setattr(auth_codex, "resolve_codex_runtime_credentials", lambda **kwargs: None)
    elif case == "too_long":
        config["elevenlabs"]["max_text_length"] = 30
    else:
        now = [100.0]
        monkeypatch.setattr(tags, "monotonic", lambda: now[0])

        def late(request):
            now[0] = 103.0
            return subscription_response()

        response["handler"] = late
    with occurrence():
        assert speak()["success"]
    assert spoken[0][0] == "Hello (literal) world."
    assert len(calls) == (1 if sent == "sent" else 0)
    [line] = outcome_lines(caplog)
    assert re.fullmatch(rf"TTS audio tags: fallback \({reason}\) after \d+ ms, request {sent}", line)
    assert "Hello" not in caplog.text and "synthetic-access" not in caplog.text


@pytest.mark.parametrize("script", [
    "[excited] Good morning! Here is your brief.",
    "Good morning. Sunny here [laughs] with the brief.",
    "The market [short pause] held steady.",
])
def test_author_tagged_script_is_spoken_as_written_without_dispatch(pilot, caplog, script):
    _, calls, spoken, secrets, _, _, speak = pilot
    caplog.set_level(logging.INFO, logger="tools.tts_audio_tags")
    with occurrence():
        assert speak(script)["success"]
    assert spoken[0][0] == script
    assert calls == secrets == []
    [line] = outcome_lines(caplog)
    assert re.fullmatch(r"TTS audio tags: fallback \(pre-tagged\) after \d+ ms, request not sent", line)


def test_ineligible_calls_log_no_outcome_line(pilot, caplog):
    config, calls, _, _, _, _, speak = pilot
    caplog.set_level(logging.INFO, logger="tools.tts_audio_tags")
    assert speak()["success"]  # no cron occurrence: an ordinary TTS call
    config["elevenlabs"]["audio_tags"]["mode"] = "disabled"
    with occurrence():
        assert speak()["success"]
    assert calls == []
    assert outcome_lines(caplog) == []
