"""Synthetic subscription Responses contracts through ordinary TTS registry dispatch."""

import asyncio
import base64
import gc
import json
from time import monotonic
from unittest.mock import Mock

import httpx
import pytest

from tests.tools import test_tts_audio_tags as _shared
from tests.tools.test_tts_audio_tags import (
    occurrence, subscription_event, subscription_response, synthetic_credentials,
)

# Re-bind the shared fixture by assignment: importing it trips F811 on every test argument.
pilot = _shared.pilot


@pytest.mark.parametrize("content,expected", [
    ('[{"offset":0,"cue":"curious"}]', "[curious] Hello [literal] world."),
    ('{"invalid":"cue document"}', "Hello [literal] world."),
])
def test_subscription_annotation_and_original_fallback(pilot, content, expected):
    _, calls, spoken, credentials, options, response, speak = pilot
    response["content"] = content
    with occurrence():
        result = speak()
    assert result["success"]
    assert spoken == [(expected, "elevenlabs", "configured-voice", None)]
    assert len(calls) == 1
    assert credentials == [{"read_only": True, "refresh_if_expiring": False}]
    assert options == [{"retries": 0, "trust_env": False}]
    assert "[curious]" not in json.dumps(result)


def test_expired_request_preparation_cannot_dispatch(pilot, monkeypatch):
    from tools import tts_audio_tags as tags

    _, calls, spoken, _, _, _, speak = pilot
    now = [100.0]
    monkeypatch.setattr(tags, "monotonic", lambda: now[0])
    build_request = httpx.AsyncClient.build_request

    def slow_build(client, *args, **kwargs):
        request = build_request(client, *args, **kwargs)
        now[0] = 103.0
        return request

    monkeypatch.setattr(httpx.AsyncClient, "build_request", slow_build)
    with occurrence():
        assert speak()["success"]
    assert calls == []
    assert spoken == [("Hello [literal] world.", "elevenlabs", "configured-voice", None)]


def synthetic_claims(claims):
    encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"synthetic.{encoded}.unsigned"


def test_exact_subscription_wire_and_native_read_only_auth(pilot, monkeypatch):
    from agent import codex_headers, secret_scope
    from hermes_cli import auth_codex
    from tools import tts_audio_tags as tags

    _, calls, spoken, _, options, _, speak = pilot
    credentials = synthetic_credentials()
    credentials["api_key"] = synthetic_claims({"https://api.openai.com/auth": {
        "chatgpt_account_id": "synthetic-account", "chatgpt_data_residency": "synthetic-region"}})
    before = dict(credentials)
    resolve = Mock(return_value=credentials)
    identity = Mock(wraps=codex_headers.codex_cloudflare_headers)
    expiry = Mock(wraps=auth_codex._codex_access_token_is_expiring)
    secret = Mock(return_value=None)
    monkeypatch.setattr(auth_codex, "resolve_codex_runtime_credentials", resolve)
    monkeypatch.setattr(auth_codex, "_codex_access_token_is_expiring", expiry)
    monkeypatch.setattr(codex_headers, "codex_cloudflare_headers", identity)
    monkeypatch.setattr(secret_scope, "get_secret", secret)
    # These ambient settings must not alter the approved route or enable a proxy.
    monkeypatch.setenv("HERMES_CODEX_BASE_URL", "https://foreign.invalid/codex")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:8080")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-unused")
    with occurrence():
        result = speak("**Hello** [literal] world.")
    assert result["success"]
    assert len(calls) == 1
    request = calls[0]
    assert request.method == "POST"
    assert str(request.url) == "https://chatgpt.com/backend-api/codex/responses"
    assert json.loads(request.content) == {
        "model": "gpt-6.1-sol", "instructions": tags._INSTRUCTION,
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "Hello [literal] world."}]}],
        "store": False, "stream": True,
    }
    assert request.headers["Authorization"] == "Bearer " + credentials["api_key"]
    assert request.headers["originator"] == "hermes-agent"
    assert request.headers["User-Agent"].startswith("HermesAgent/")
    assert request.headers["ChatGPT-Account-ID"] == "synthetic-account"
    assert request.headers["x-openai-internal-codex-residency"] == "synthetic-region"
    assert request.headers["Accept"] == "text/event-stream"
    assert request.headers["Accept-Encoding"] == "identity"
    assert request.headers["Content-Type"] == "application/json"
    resolve.assert_called_once_with(read_only=True, refresh_if_expiring=False)
    identity.assert_called_once_with(credentials["api_key"], base_url="https://chatgpt.com/backend-api/codex")
    expiry.assert_called_once_with(credentials["api_key"], 0)
    secret.assert_not_called()
    assert credentials == before
    assert options == [{"retries": 0, "trust_env": False}]
    assert spoken == [("[curious] Hello [literal] world.", "elevenlabs", "configured-voice", None)]


@pytest.mark.parametrize("field,value", [
    ("provider", "codex"), ("provider", "openai"), ("model", "synthetic-other-model"),
    ("credential_ref", "OPENAI_API_KEY"), ("approval_ref", " "), ("extra", "unapproved"),
    ("endpoint", "https://chatgpt.com/backend-api/codex/responses/"),
    ("endpoint", "https://chatgpt.com:443/backend-api/codex/responses"),
    ("endpoint", "https://chatgpt.com/backend-api/codex/responses?route=other"),
    ("endpoint", "https://chatgpt.com/backend-api/codex/chat/completions"),
    ("endpoint", "https://foreign.invalid/backend-api/codex/responses"),
])
def test_only_exact_recipient_qualifies_before_auth(pilot, field, value):
    config, calls, spoken, credentials, _, _, speak = pilot
    config["elevenlabs"]["audio_tags"]["recipient"][field] = value
    with occurrence():
        assert speak()["success"]
    assert calls == credentials == []
    assert spoken == [("Hello [literal] world.", "elevenlabs", "configured-voice", None)]


@pytest.mark.parametrize("field,value", [
    ("provider", "openai"), ("auth_mode", "api_key"),
    ("base_url", "https://foreign.invalid/codex"),
    ("base_url", "https://chatgpt.com/backend-api/codex/"),
    ("base_url", "https://chatgpt.com:443/backend-api/codex"),
    ("api_key", ""), ("api_key", " "), ("api_key", None), ("api_key", 123),
    ("api_key", synthetic_claims({"exp": 0})),
])
def test_invalid_native_credentials_never_dispatch_or_mutate(pilot, monkeypatch, field, value, caplog):
    from hermes_cli import auth_codex

    _, calls, spoken, _, _, _, speak = pilot
    credentials = synthetic_credentials()
    credentials[field] = value
    before = dict(credentials)
    resolve = Mock(return_value=credentials)
    monkeypatch.setattr(auth_codex, "resolve_codex_runtime_credentials", resolve)
    with occurrence():
        result = speak()
    assert result["success"]
    resolve.assert_called_once_with(read_only=True, refresh_if_expiring=False)
    assert credentials == before
    assert calls == []
    assert spoken == [("Hello [literal] world.", "elevenlabs", "configured-voice", None)]
    assert "synthetic-access" not in caplog.text + json.dumps(result)


def frame(event, *, crlf=False, multiline=False):
    newline = "\r\n" if crlf else "\n"
    data = json.dumps(event, ensure_ascii=False, indent=2 if multiline else None)
    return (newline.join("data: " + line for line in data.splitlines()) + newline * 2).encode()


class SyntheticStream(httpx.AsyncByteStream):
    def __init__(self, chunks, *, stall=False, late=None):
        self.chunks, self.stall, self.late = chunks, stall, late
        self.tail_read = False
        self.cancelled = False
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk
        self.tail_read = True
        if self.stall:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled = True
                if self.late is None:
                    raise
                yield self.late

    async def aclose(self):
        self.closed = True


@pytest.mark.parametrize("chunk_size", [1, 7, 16384])
def test_fragmented_multiline_crlf_uses_only_completed_output_without_waiting_for_eof(pilot, chunk_size):
    _, calls, spoken, _, _, response, speak = pilot
    completed = subscription_event()
    completed["response"]["output"].insert(0, {"type": "reasoning", "summary": ["synthetic café"]})
    wire = frame({"type": "response.output_text.delta", "delta": "ignore this rewrite"}, crlf=True)
    wire += frame(completed, crlf=True, multiline=True)
    stream = SyntheticStream([wire[i:i + chunk_size] for i in range(0, len(wire), chunk_size)], stall=True)
    response["handler"] = lambda request: httpx.Response(
        200, headers={"Content-Type": "text/event-stream; charset=utf-8"}, stream=stream)
    with occurrence():
        assert speak()["success"]
    assert len(calls) == 1
    assert spoken == [("[curious] Hello [literal] world.", "elevenlabs", "configured-voice", None)]
    assert stream.closed
    assert not stream.tail_read


@pytest.mark.parametrize("field,value", [
    ("status", "incomplete"), ("status", "failed"), ("status", None),
    ("model", "synthetic-other-model"), ("model", None),
    ("output", []), ("output", {}), ("output", [None]),
    ("output", [{"type": "function_call", "name": "synthetic-tool"}]),
    ("output", [{"type": "unknown"}]),
    ("error", {"message": "synthetic-private-body"}),
    ("incomplete_details", {"reason": "max_output_tokens"}),
])
def test_unusable_terminal_response_preserves_original(pilot, field, value, caplog):
    _, calls, spoken, _, _, response, speak = pilot
    event = subscription_event()
    event["response"][field] = value
    response["handler"] = lambda request: httpx.Response(
        200, headers={"Content-Type": "text/event-stream"}, content=frame(event))
    with occurrence():
        result = speak()
    assert result["success"]
    assert len(calls) == 1
    assert spoken == [("Hello [literal] world.", "elevenlabs", "configured-voice", None)]
    assert "synthetic-private-body" not in caplog.text + json.dumps(result)


@pytest.mark.parametrize("field,value", [
    ("role", "user"), ("status", "in_progress"), ("type", "function_call"),
    ("content", []), ("content", "synthetic-private-body"),
    ("content", [{"type": "refusal", "refusal": "synthetic-private-body"}]),
    ("content", [{"type": "output_text", "text": None}]),
    ("content", [{"type": "unknown", "text": "[]"}]),
    ("content", [{"type": "output_text", "text": "[]"}, {"type": "output_text", "text": "[]"}]),
])
def test_only_one_completed_assistant_text_is_accepted(pilot, field, value):
    _, calls, spoken, _, _, response, speak = pilot
    event = subscription_event()
    event["response"]["output"][0][field] = value
    response["handler"] = lambda request: httpx.Response(
        200, headers={"Content-Type": "text/event-stream"}, content=frame(event))
    with occurrence():
        assert speak()["success"]
    assert len(calls) == 1
    assert spoken == [("Hello [literal] world.", "elevenlabs", "configured-voice", None)]


@pytest.mark.parametrize("case", [
    "delta_only", "incomplete", "failed", "error", "refusal", "malformed", "duplicate_keys",
    "duplicate_event", "mismatched_event", "multiple_messages", "multiple_completions",
    "unterminated", "event_cap", "aggregate_cap", "wrong_content_type",
])
def test_stream_failures_are_private_and_use_original_once(pilot, case, caplog):
    _, calls, spoken, _, _, response, speak = pilot
    event = subscription_event()
    data = frame(event)
    variants = {
        "delta_only": frame({"type": "response.output_text.delta", "delta": '[{"offset":0,"cue":"curious"}]'}),
        "incomplete": frame({"type": "response.incomplete"}),
        "failed": frame({"type": "response.failed"}),
        "error": frame({"type": "error", "message": "synthetic-private-body"}),
        "refusal": frame({"type": "response.refusal.done", "refusal": "synthetic-private-body"}) + data,
        "malformed": b"data: synthetic-private-body\n\n",
        "duplicate_keys": data.replace(b'"status": "completed"', b'"status": "failed", "status": "completed"', 1),
        "duplicate_event": b"event: response.completed\nevent: response.completed\n" + data,
        "mismatched_event": b"event: response.failed\n" + data,
        "multiple_completions": data + data,
        "unterminated": data.rstrip(b"\n"),
        "event_cap": b"data: " + b"x" * 16385,
        "aggregate_cap": b": " + b"x" * 12000 + b"\n\n: " + b"x" * 5000 + b"\n\n" + data,
    }
    if case == "multiple_messages":
        event["response"]["output"] *= 2
        data = frame(event)
    wire = variants.get(case, data)
    stream = SyntheticStream([wire[i:i + 64] for i in range(0, len(wire), 64)]
                             if case == "aggregate_cap" else [wire])
    content_type = "application/json" if case == "wrong_content_type" else "text/event-stream"
    response["handler"] = lambda request: httpx.Response(
        200, headers={"Content-Type": content_type}, stream=stream)
    with occurrence():
        result = speak()
        assert speak()["success"]  # The same occurrence cannot retry the failed annotation.
    assert result["success"]
    assert len(calls) == 1
    assert spoken == [("Hello [literal] world.", "elevenlabs", "configured-voice", None)] * 2
    assert stream.closed
    assert "synthetic-private-body" not in caplog.text + json.dumps(result)
    assert "synthetic-access" not in caplog.text + json.dumps(result)


@pytest.mark.parametrize("late", [False, True])
def test_stalled_stream_cancels_and_ignores_late_terminal_event(pilot, late):
    _, calls, spoken, _, _, response, speak = pilot
    stream = SyntheticStream([frame({"type": "response.output_text.delta", "delta": "[]"})],
                             stall=True, late=frame(subscription_event()) if late else None)
    response["handler"] = lambda request: httpx.Response(
        200, headers={"Content-Type": "text/event-stream"}, stream=stream)
    with occurrence():
        assert speak()["success"]
    assert len(calls) == 1
    assert spoken == [("Hello [literal] world.", "elevenlabs", "configured-voice", None)]
    assert stream.cancelled and stream.closed


def test_success_still_closes_transport(pilot, monkeypatch):
    _, calls, spoken, _, _, _, speak = pilot
    closed = []

    class ClosingTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            calls.append(request)
            return subscription_response()

        async def aclose(self):
            closed.append(True)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: ClosingTransport())
    with occurrence():
        assert speak()["success"]
    assert len(calls) == 1
    assert spoken[0][0] == "[curious] Hello [literal] world."
    assert closed == [True]


@pytest.mark.parametrize("completed", [False, True])
def test_done_marker_requires_completed_response(pilot, completed):
    _, calls, spoken, _, _, response, speak = pilot
    wire = (frame(subscription_event()) if completed else b"") + b"data: [DONE]\n\n"
    response["handler"] = lambda request: httpx.Response(
        200, headers={"Content-Type": "text/event-stream"}, content=wire)
    with occurrence():
        assert speak()["success"]
    assert len(calls) == 1
    expected = "[curious] Hello [literal] world." if completed else "Hello [literal] world."
    assert spoken == [(expected, "elevenlabs", "configured-voice", None)]


@pytest.mark.parametrize("constant", [float("nan"), float("inf"), float("-inf")])
def test_nonstandard_json_is_rejected_even_in_ignored_metadata(pilot, constant):
    _, calls, spoken, _, _, response, speak = pilot
    event = subscription_event()
    event["response"]["usage"] = {"synthetic": constant}
    response["handler"] = lambda request: httpx.Response(
        200, headers={"Content-Type": "text/event-stream"}, content=frame(event))
    with occurrence():
        assert speak()["success"]
    assert len(calls) == 1
    assert spoken == [("Hello [literal] world.", "elevenlabs", "configured-voice", None)]


def test_early_terminal_closes_stream_iterators_without_unawaited_coroutines(pilot, recwarn, caplog):
    _, _, spoken, _, _, response, speak = pilot
    stream = SyntheticStream([frame(subscription_event())], stall=True)
    response["handler"] = lambda request: httpx.Response(
        200, headers={"Content-Type": "text/event-stream"}, stream=stream)
    with occurrence():
        assert speak()["success"]
    gc.collect()
    assert spoken[0][0] == "[curious] Hello [literal] world."
    assert stream.closed and not stream.tail_read
    assert not [warning for warning in recwarn if "never awaited" in str(warning.message)]
    assert "Task was destroyed" not in caplog.text


def test_stalled_generator_finalizer_shares_deadline_and_discards_private_error(pilot, caplog):
    _, calls, spoken, _, _, response, speak = pilot
    finalized = []

    class HeldFinalizer(SyntheticStream):
        async def __aiter__(self):
            try:
                yield frame(subscription_event())
            finally:
                try:
                    await asyncio.Event().wait()
                finally:
                    finalized.append(True)
                    raise RuntimeError("synthetic-private-finalizer")

    stream = HeldFinalizer([])
    response["handler"] = lambda request: httpx.Response(
        200, headers={"Content-Type": "text/event-stream"}, stream=stream)
    started = monotonic()
    with occurrence():
        result = speak()
    assert monotonic() - started < 3.0
    assert result["success"]
    assert len(calls) == 1
    assert stream.closed and finalized == [True]
    assert spoken == [("Hello [literal] world.", "elevenlabs", "configured-voice", None)]
    assert "synthetic-private-finalizer" not in caplog.text + json.dumps(result)
