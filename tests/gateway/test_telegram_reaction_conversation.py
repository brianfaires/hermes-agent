"""Fork: a fresh human reaction on Telegram becomes the reactor's turn; Telegram SDK is mocked by gateway conftest."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from gateway.config import PlatformConfig
from plugins.platforms.telegram.adapter import TelegramAdapter


@pytest.mark.asyncio
async def test_registered_reaction_enters_normal_external_handoff(adapter, monkeypatch):
    from plugins.platforms.telegram import adapter as telegram_adapter

    delivered = []
    del adapter.handle_message  # Exercise the ordinary base-adapter admission path.
    adapter._message_handler = AsyncMock()
    monkeypatch.setattr(adapter, "_start_session_processing", lambda event, key: delivered.append(event) or True)
    adapter._owner_profile = "receiving"
    app = Mock()
    with patch("telegram.ext.MessageReactionHandler") as native_handler, patch.object(telegram_adapter, "TypeHandler") as observer:
        adapter._register_handlers(app)
        callback = native_handler.call_args.args[0]
        app.add_handler.assert_any_call(native_handler.return_value)
        app.add_handler.assert_any_call(observer.return_value, group=99)
    await callback(ordinary_update(), None)
    assert len(delivered) == 1
    event = delivered[0]
    assert event.source.user_id == "88"
    assert event.source.chat_id == "-100"
    assert event.source.chat_type == "group"
    assert event.source.profile == "receiving"
    assert event.source._transport_adapter_ref() is adapter
    assert event.message_id == event.source.message_id == "reaction:10"
    assert event.reply_to_message_id == event.reply_anchor_override == "472"
    assert event.platform_update_id == 10
    assert event.internal is False
    assert event.allow_gateway_control is False
    assert event.prompt_response is None
    assert event.raw_message is None
    assert event.source.role_authorized is False
    assert event.text == "[Reacted 👍 to message 472]"


@pytest.mark.asyncio
async def test_reaction_reaches_normal_runner_authorization_denial(adapter):
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    runner.config = SimpleNamespace(multiplex_profiles=False)
    runner._scale_to_zero_note_real_inbound = Mock()
    runner._hm_pre_gateway_dispatch_hook = AsyncMock(side_effect=lambda event, source: event)
    runner._is_user_authorized_for_source = Mock(return_value=False)
    runner._hm_offer_pairing_code = AsyncMock()
    runner._admit_bot_message_for_source = Mock()
    runner._admit_bot_chain = Mock()
    runner._hm_pending_reply_intercepts = AsyncMock()
    runner._run_agent = AsyncMock()
    adapter._handle_exec_approval_callback = AsyncMock()

    await adapter._handle_reaction_message(ordinary_update(), None)
    adapter.handle_message.assert_awaited_once()
    event = adapter.handle_message.await_args.args[0]

    assert await runner._handle_message(event) is None
    runner._is_user_authorized_for_source.assert_called_once_with(event.source)
    assert runner._is_user_authorized_for_source.call_args.args[0] is event.source
    runner._hm_pre_gateway_dispatch_hook.assert_awaited_once_with(event, event.source)
    assert event.internal is False
    assert event.allow_gateway_control is False
    assert event.prompt_response is None
    assert event.source.role_authorized is False
    runner._hm_offer_pairing_code.assert_not_called()
    runner._admit_bot_message_for_source.assert_not_called()
    runner._admit_bot_chain.assert_not_called()
    runner._hm_pending_reply_intercepts.assert_not_called()
    adapter._handle_exec_approval_callback.assert_not_called()
    runner._run_agent.assert_not_called()


def ordinary_update(**changes):
    reaction = dict(
        user=SimpleNamespace(id=88, is_bot=False), actor_chat=None,
        chat=SimpleNamespace(id=-100, type="supergroup", is_forum=False),
        message_id=472, date=datetime.now(UTC),
        old_reaction=[], new_reaction=[SimpleNamespace(type="emoji", emoji="👍")])
    reaction.update(changes)
    return SimpleNamespace(update_id=10, message_reaction=SimpleNamespace(**reaction))


@pytest.fixture
def adapter():
    from gateway import rich_sent_store
    rich_sent_store.record("-100", "472", "Deploy v2 now?")  # the bot's own message: it is addressed
    return group_adapter()


def group_adapter(**extra):
    instance = TelegramAdapter(PlatformConfig(enabled=True, token="111:offline-test", extra={
        "group_allow_from": ["88"], "allowed_chats": ["-100"],
        "require_mention": True, **extra,
    }))
    instance.handle_message = AsyncMock()
    return instance


@pytest.mark.asyncio
async def test_require_mention_group_drops_a_reaction_to_a_message_the_bot_did_not_send():
    """A reaction names no bot: in a require_mention group only the bot whose message it marks takes
    a turn, so a 👍 on a human's (or another bot's) message does not start one on every bot."""
    adapter = group_adapter()
    await adapter._handle_reaction_message(ordinary_update(message_id=999), None)
    adapter.handle_message.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [{"require_mention": False}, {"free_response_chats": ["-100"]}])
async def test_unaddressed_group_reaction_is_a_turn_where_any_message_would_be(extra):
    adapter = group_adapter(**extra)
    await adapter._handle_reaction_message(ordinary_update(message_id=999), None)
    assert adapter.handle_message.await_args.args[0].text == "[Reacted 👍 to message 999]"


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"old_reaction": [SimpleNamespace(type="emoji", emoji="👍")], "new_reaction": []},  # removed
    {"old_reaction": [SimpleNamespace(type="emoji", emoji="👍")]},  # unchanged
    {"date": datetime.now(UTC) - timedelta(seconds=121)},  # replayed after a reconnect
    {"user": SimpleNamespace(id=88, is_bot=True)},
    {"actor_chat": SimpleNamespace(id=-100)},
    {"chat": SimpleNamespace(id=-100, type="supergroup", is_forum=True)},
    {"chat": SimpleNamespace(id=-200, type="group", is_forum=None)},  # not an allowed chat
])
async def test_not_a_fresh_authorized_reaction_does_not_handoff(adapter, changes):
    await adapter._handle_reaction_message(ordinary_update(**changes), None)
    adapter.handle_message.assert_not_awaited()


def dm_adapter(extra=None, authorized=("88",)):
    instance = TelegramAdapter(PlatformConfig(enabled=True, token="111:offline-test", extra=extra or {}))
    instance.set_authorization_check(lambda user_id, *_a, **_k: user_id in authorized)
    instance.handle_message = AsyncMock()
    return instance


DM = SimpleNamespace(id=88, type="private", is_forum=None)


@pytest.mark.asyncio
async def test_dm_reaction_from_an_authorized_user_is_their_turn():
    adapter = dm_adapter({"allowed_chats": ["-100"], "allowed_topics": ["5"]})  # group-only gates
    await adapter._handle_reaction_message(ordinary_update(chat=DM), None)
    event = adapter.handle_message.await_args.args[0]
    assert event.source.chat_type == "dm" and event.source.chat_id == "88"
    assert event.text == "[Reacted 👍 to message 472]"
    assert event.reply_to_text is None  # nothing indexed for 472


@pytest.mark.asyncio
async def test_reaction_is_judged_on_the_policy_a_cold_check_loads():
    """The sync check would block the gateway loop on a cold secret pull; it is awaited first."""
    adapter, loaded = dm_adapter(), []

    async def prepare():
        loaded.append(True)

    def check(user_id, *_a, **_k):
        return bool(loaded)

    check.prepare = prepare
    adapter.set_authorization_check(check)
    await adapter._handle_reaction_message(ordinary_update(chat=DM), None)
    adapter.handle_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_reaction_carries_the_text_of_the_message_it_targets():
    from gateway import rich_sent_store
    rich_sent_store.record("88", "472", "Deploy v2 now?")
    adapter = dm_adapter()
    await adapter._handle_reaction_message(ordinary_update(chat=DM), None)
    event = adapter.handle_message.await_args.args[0]
    assert (event.reply_to_message_id, event.reply_to_text, event.reply_to_is_own_message) == (
        "472", "Deploy v2 now?", True)


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter_args", [
    {"authorized": ()},  # stranger: no turn, no pairing reply
    {"extra": {"dm_topics": [{"chat_id": 88, "topics": []}]}},  # topic lanes: nowhere to route
])
async def test_dm_reaction_is_dropped(adapter_args):
    adapter = dm_adapter(**adapter_args)
    await adapter._handle_reaction_message(ordinary_update(chat=DM), None)
    adapter.handle_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_custom_emoji_is_named_generically(adapter):
    update = ordinary_update(new_reaction=[SimpleNamespace(type="custom_emoji", custom_emoji_id="5")])
    await adapter._handle_reaction_message(update, None)
    assert adapter.handle_message.await_args.args[0].text == "[Reacted a custom emoji to message 472]"


@pytest.mark.asyncio
async def test_group_reaction_from_a_member_the_allowlist_refuses_is_dropped():
    adapter = dm_adapter({"allowed_chats": ["-100"], "group_allow_from": ["88"]}, authorized=("88",))
    stranger = SimpleNamespace(id=99, is_bot=False, first_name="Guest", username=None)
    await adapter._handle_reaction_message(ordinary_update(user=stranger), None)
    adapter.handle_message.assert_not_awaited()
