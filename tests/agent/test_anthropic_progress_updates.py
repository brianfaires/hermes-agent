"""Anthropic progress updates reach the user as interim messages.

Claude Opus 5.5 (and the other families in ``PROGRESS_UPDATE_MODELS``) returns the notes it
writes between tool calls as progress-update ``thinking`` blocks; only a short one still comes back as
a ``text`` block. Hermes requested ``thinking.display="summarized"``, under which an update is
indistinguishable from reasoning, so a longer multi-line update was stored as reasoning and never
sent: in a Telegram DM only the tool-progress line and the final reply arrived. A turn that delivers
interim commentary now asks for ``display="updates"`` (reasoning comes back empty, each update keeps
its summary text) and hands the update text to the interim callback as its own message.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from agent.anthropic_adapter import _COMMON_BETAS, _FAST_MODE_BETA, _OAUTH_ONLY_BETAS, build_anthropic_kwargs
from agent.progress_updates import (
    THINKING_UPDATES_BETA, progress_update_texts, request_agent_progress_updates, split_progress_updates,
)
from agent.transports.anthropic import AnthropicTransport

_REASONING = {"enabled": True, "effort": "medium"}
_MESSAGES = [{"role": "user", "content": "Status"}]
_UPDATE = (
    "**Board check**\n"
    "- 1 item is flagged for you: the weekly repo review needs a pick\n"
    "- Nothing is running right now\n\n"
    "Pulling recent progress next."
)


def _betas(kwargs: dict) -> list[str]:
    header = (kwargs.get("extra_headers") or {}).get("anthropic-beta", "")
    return header.split(",") if header else []


# Request side ---------------------------------------------------------------


def _build(model, *, commentary=True, in_call=False, base_url=None, is_oauth=False, **params) -> dict:
    kwargs = build_anthropic_kwargs(model, _MESSAGES, None, 4096, _REASONING, base_url=base_url, is_oauth=is_oauth,
                                    **params)
    request_agent_progress_updates(
        SimpleNamespace(model=model, _anthropic_base_url=base_url, _is_anthropic_oauth=is_oauth, voice_call_turn=in_call,
                        interim_assistant_callback=print if commentary else None), kwargs)
    return kwargs


@pytest.mark.parametrize("model", ["claude-opus-5-5", "claude-sonnet-5.5", "claude-opus-5-6", "claude-sonnet-5.6",
                                   "claude-fable-5-2", "claude-mythos-5-1"])
def test_progress_update_models_request_updates_display_with_its_beta(model):
    kwargs = _build(model)

    assert kwargs["thinking"] == {"type": "adaptive", "display": "updates"}
    # Per-request extra_headers replace the client's anthropic-beta header, so the common set rides along.
    assert _betas(kwargs) == [*_COMMON_BETAS, THINKING_UPDATES_BETA]


def test_a_voice_call_turn_keeps_its_notes_out_of_the_chat():
    """A note would sound a new-message ding and be spoken in the call."""
    kwargs = _build("claude-sonnet-5-6", in_call=True)

    assert kwargs["thinking"]["display"] == "summarized"
    assert THINKING_UPDATES_BETA not in _betas(kwargs)


def test_oauth_and_fast_mode_betas_survive_the_rebuilt_header():
    kwargs = _build("claude-opus-5-5", is_oauth=True, fast_mode=True)

    assert set(_betas(kwargs)) >= {*_COMMON_BETAS, *_OAUTH_ONLY_BETAS, _FAST_MODE_BETA, THINKING_UPDATES_BETA}
    assert kwargs["extra_body"]["speed"] == "fast"


@pytest.mark.parametrize(
    ("model", "base_url", "commentary"),
    [
        ("claude-opus-5-5", None, False),  # the turn shows no interim commentary
        ("claude-opus-4-8", None, True),  # writes its notes as text blocks: nothing to opt into
        ("claude-opus-5-5", "https://gateway.example.com/anthropic", True),  # third-party endpoint
    ],
    ids=["not-requested", "model-without-updates", "third-party-endpoint"],
)
def test_other_requests_keep_summarized_thinking_and_no_updates_beta(model, base_url, commentary):
    kwargs = _build(model, base_url=base_url, commentary=commentary)

    assert kwargs["thinking"]["display"] == "summarized"
    assert THINKING_UPDATES_BETA not in _betas(kwargs)


# Response side --------------------------------------------------------------


def _response(*blocks, stop_reason="tool_use"):
    return SimpleNamespace(content=list(blocks), stop_reason=stop_reason, stop_details=None)


_REASONING_BLOCK = SimpleNamespace(type="thinking", thinking="", signature="sig-reasoning")
_UPDATE_BLOCK = SimpleNamespace(type="thinking", thinking=_UPDATE, signature="sig-update")
_TOOL_BLOCK = SimpleNamespace(type="tool_use", id="toolu_1", name="todo_list", input={})


def test_updates_display_reads_thinking_text_as_progress_updates():
    normalized = split_progress_updates(
        SimpleNamespace(_wire_thinking_display="updates"),
        AnthropicTransport().normalize_response(_response(_REASONING_BLOCK, _UPDATE_BLOCK, _TOOL_BLOCK)))

    assert normalized.progress_updates == [_UPDATE]
    assert normalized.reasoning is None
    assert normalized.content is None
    # Both signed blocks still replay unchanged, the empty reasoning block included.
    assert [d["signature"] for d in normalized.reasoning_details] == ["sig-reasoning", "sig-update"]


def test_summarized_display_keeps_thinking_text_as_reasoning():
    normalized = AnthropicTransport().normalize_response(_response(_REASONING_BLOCK, _UPDATE_BLOCK, _TOOL_BLOCK))

    assert normalized.progress_updates is None
    assert _UPDATE in normalized.reasoning


# Whole turn: request -> response -> interim delivery ---------------------------


class _AnthropicEndpoint:
    """Local Messages endpoint: a progress update before a tool call, then a final answer."""

    def __init__(self) -> None:
        self.requests: list[tuple[dict, dict]] = []
        endpoint = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):  # model metadata probes
                body = json.dumps({"object": "list", "data": []}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                last = (body.get("messages") or [{}])[-1].get("content")
                answered = isinstance(last, list) and any(
                    isinstance(b, dict) and b.get("type") == "tool_result" for b in last)
                main = bool(body.get("tools"))  # auxiliary calls (titles, warmers) carry no tools
                if main:
                    endpoint.requests.append((dict(self.headers), body))
                frames = endpoint._tool_turn() if main and not answered else endpoint._final_turn()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                for frame in frames:
                    self.wfile.write(frame.encode())
                self.wfile.flush()

            def log_message(self, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self._server.server_port}/v1"

    @staticmethod
    def _event(kind, **payload):
        return f"event: {kind}\ndata: {json.dumps({'type': kind, **payload})}\n\n"

    def _message(self, blocks, stop_reason):
        yield self._event("message_start", message={
            "id": "msg_fixture", "type": "message", "role": "assistant", "model": "claude-opus-5-5", "content": [],
            "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 0}})
        for index, (start, deltas) in enumerate(blocks):
            yield self._event("content_block_start", index=index, content_block=start)
            for delta in deltas:
                yield self._event("content_block_delta", index=index, delta=delta)
            yield self._event("content_block_stop", index=index)
        yield self._event("message_delta", delta={"stop_reason": stop_reason, "stop_sequence": None},
                          usage={"output_tokens": 1})
        yield self._event("message_stop")

    def _tool_turn(self):
        thinking = {"type": "thinking", "thinking": "", "signature": ""}
        return self._message([
            (thinking, [{"type": "signature_delta", "signature": "sig-reasoning"}]),
            (thinking, [{"type": "thinking_delta", "thinking": _UPDATE},
                        {"type": "signature_delta", "signature": "sig-update"}]),
            ({"type": "tool_use", "id": "toolu_1", "name": "todo_list", "input": {}},
             [{"type": "input_json_delta", "partial_json": "{}"}]),
        ], "tool_use")

    def _final_turn(self):
        return self._message([({"type": "text", "text": ""}, [{"type": "text_delta", "text": "All clear."}])],
                             "end_turn")

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture()
def endpoint(monkeypatch):
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    # The fixture stands in for api.anthropic.com: the updates display is native-only.
    import agent.anthropic_adapter as adapter
    monkeypatch.setattr(adapter, "_is_third_party_anthropic_endpoint", lambda base_url: False)
    server = _AnthropicEndpoint()
    yield server
    server.close()


def _run_turn(server: _AnthropicEndpoint, *, reasoning_callback=None):
    from run_agent import AIAgent

    agent = AIAgent(
        model="claude-opus-5-5", provider="custom", base_url=server.url, api_key="fixture",
        api_mode="anthropic_messages", quiet_mode=True, skip_memory=True, skip_context_files=True,
        enabled_toolsets=["todo"], max_iterations=4, reasoning_config=dict(_REASONING),
    )
    interim: list[str] = []
    agent.interim_assistant_callback = lambda text, already_streamed=False: interim.append(text)
    agent.reasoning_callback = reasoning_callback
    result = agent.run_conversation("Status")
    return result, interim


def test_thinking_first_markdown_update_before_a_tool_call_is_its_own_interim_message(endpoint):
    result, interim = _run_turn(endpoint)

    assert result["final_response"] == "All clear."
    assert interim == [_UPDATE]
    first_headers, first_body = endpoint.requests[0]
    assert first_body["thinking"]["display"] == "updates"
    assert THINKING_UPDATES_BETA in first_headers.get("anthropic-beta", "").split(",")
    tool_row = next(m for m in result["messages"] if m.get("role") == "assistant" and m.get("tool_calls"))
    assert progress_update_texts(tool_row) == [_UPDATE]
    assert not (tool_row.get("reasoning") or "").strip()  # the update is not filed as reasoning


def test_a_turn_streaming_reasoning_keeps_summarized_thinking(endpoint):
    reasoning: list[str] = []
    result, interim = _run_turn(endpoint, reasoning_callback=reasoning.append)

    assert result["final_response"] == "All clear."
    assert endpoint.requests[0][1]["thinking"]["display"] == "summarized"
    assert interim == []  # the note stays on the reasoning channel this viewer shows
    assert _UPDATE in "".join(reasoning)
