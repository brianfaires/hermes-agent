"""Discord voice event acknowledgements: the gateway hook every event site calls (it keeps the
admitted conversation, delivery bot and profile scope), the profile phrase catalog
(``voice/acknowledgements.yaml``) and the adapter's playback of a catalog event."""
import asyncio
import json
import logging
from contextlib import asynccontextmanager
from contextvars import ContextVar
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway import voice_call
from gateway.config import Platform, PlatformConfig
from gateway.run_voice import GatewayVoiceMixin
from gateway.voice_call import play_voice_event_ack
from gateway.session import SessionSource
from gateway.slash_commands_model import GatewayModelCommandsMixin
from plugins.platforms.discord import adapter as native
from plugins.platforms.discord import voice_acknowledgements as catalog


class Runner(GatewayVoiceMixin):
    """Two multiplexed Discord bots ('first', 'second'), each with a call in guild 1 bound to chat 10."""

    def __init__(self):
        self.active = ContextVar('test_voice_profile', default=None)
        self.spoken = []
        self.adapters = {}
        for profile in ('first', 'second'):
            async def speak(guild, event, *, user_turn_count=None, model='', owner=profile, **kwargs):
                self.spoken.append((owner, self.active.get(), guild, event, user_turn_count))
                return True
            self.adapters[profile] = SimpleNamespace(
                _voice_text_channels={1: 10}, voice_mixer_active=lambda guild: True,
                _auto_tts_disabled_chats=set(), _auto_tts_enabled_chats=set(), play_voice_event_ack=speak,
                _voice_input_callback=None, _on_voice_disconnect=None, _voice_mode_getter=None)
        self.running = set()
        self._voice_mode = {}
        self.saved = 0

    def _save_voice_modes(self):
        self.saved += 1

    def _adapter_profile_for_source(self, source):
        return source.profile

    def _session_key_for_source(self, source):
        return f'{source.profile}:{source.chat_id}'

    def _is_session_running(self, key):
        return key in self.running

    def _delivery_adapter_for(self, source):
        return self.adapters[source.profile]

    def _adapter_for_source(self, source):
        return self._delivery_adapter_for(source)

    @asynccontextmanager
    async def _async_profile_scope_for_source(self, source):
        token = self.active.set(source.profile)
        try:
            yield
        finally:
            self.active.reset(token)


def source(profile='second', chat='10'):
    return SessionSource(platform=Platform.DISCORD, chat_id=chat, profile=profile)


# -- The gateway hook -------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_events_use_delivery_profile_and_binding():
    runner = Runner()
    assert await play_voice_event_ack(runner, source(), 'model_switch')
    assert runner.spoken == [('second', 'second', 1, 'model_switch', None)]
    assert runner.active.get() is None
    assert not await play_voice_event_ack(runner, source(chat='20'), 'join')
    runner.adapters['second']._auto_tts_disabled_chats.add('10')
    assert not await play_voice_event_ack(runner, source(), 'cancellation')
    assert len(runner.spoken) == 1


@pytest.mark.asyncio
async def test_join_notification_rejects_foreign_adapter_or_changed_binding():
    runner = Runner()
    assert not await runner._acknowledge_voice_join(
        runner.adapters['first'], 1, source().to_dict(), restarted=True)
    adapter = runner.adapters['second']
    assert await runner._acknowledge_voice_join(adapter, 1, source().to_dict(), restarted=True)
    assert runner.spoken == [('second', 'second', 1, 'restart_join', None)]
    adapter._voice_text_channels[1] = 20
    assert not await runner._acknowledge_voice_join(adapter, 1, source().to_dict(), restarted=False)


@pytest.mark.asyncio
async def test_startup_join_ack_waits_for_adapter_publication():
    """Regression: a startup autojoin acks from inside connect(), before the runner publishes the
    adapter, so nothing delivered for the chat and the restart greeting was skipped."""
    runner = Runner()
    adapter = runner.adapters['second']
    published = asyncio.Event()

    def delivery(source):
        return adapter if published.is_set() else None

    runner._delivery_adapter_for = delivery
    ack = asyncio.ensure_future(
        runner._acknowledge_voice_join(adapter, 1, source().to_dict(), restarted=True))
    await asyncio.sleep(0)
    assert not ack.done()
    published.set()
    assert await ack
    assert runner.spoken == [('second', 'second', 1, 'restart_join', None)]


@pytest.mark.asyncio
async def test_scope_await_cannot_adopt_a_new_binding():
    runner = Runner()

    @asynccontextmanager
    async def scope(origin):
        runner.adapters['second']._voice_text_channels[1] = 20
        yield

    runner._async_profile_scope_for_source = scope
    assert not await play_voice_event_ack(runner, source(), 'join')
    assert runner.spoken == []


@pytest.mark.asyncio
@pytest.mark.parametrize('error', [None, 'refused'])
async def test_model_ack_only_after_successful_commit(monkeypatch, error):
    runner = Runner()
    runner._switch_cached_agent_model = MagicMock(return_value=error)
    runner._record_switch_metrics = MagicMock()
    runner._record_model_switch = AsyncMock(return_value=None)
    runner._model_switch_confirmation = AsyncMock(return_value='changed')
    monkeypatch.setattr('gateway.session_setting_commands.local_authority_live', lambda *a: (None, None))
    ctx = SimpleNamespace(one_turn=False, reasoning_effort='', persist_global=False, session_key='k')
    reply = await GatewayModelCommandsMixin._commit_model_switch_locked(
        runner, SimpleNamespace(new_model='openai/gpt-x'), ctx, source=source(), picker=False)
    assert reply == (error or 'changed')
    await asyncio.gather(*voice_call._event_ack_tasks)
    assert len(runner.spoken) == (0 if error else 1)
    if not error:
        assert runner.spoken[0][3] == 'model_switch'


@pytest.mark.asyncio
async def test_command_reply_does_not_wait_for_speech():
    runner = Runner()
    release = asyncio.Event()

    async def slow(guild, event, *, user_turn_count=None, model=''):
        await release.wait()
        runner.spoken.append(event)
        return True

    runner.adapters['second'].play_voice_event_ack = slow
    task = play_voice_event_ack(runner, source(), 'cancellation')
    await asyncio.sleep(0)
    assert not task.done() and runner.spoken == []
    release.set()
    assert await task and runner.spoken == ['cancellation']


@pytest.mark.asyncio
@pytest.mark.parametrize('restarted,idle_event', [(False, 'join'), (True, 'restart_join')])
async def test_join_while_session_mid_turn_speaks_busy(restarted, idle_event):
    runner = Runner()
    adapter = runner.adapters['second']
    assert await runner._acknowledge_voice_join(adapter, 1, source().to_dict(), restarted=restarted)
    runner.running.add('second:10')
    assert await runner._acknowledge_voice_join(adapter, 1, source().to_dict(), restarted=restarted)
    assert [s[3] for s in runner.spoken] == [idle_event, 'busy']


@pytest.mark.asyncio
async def test_auto_join_adopts_voice_session_and_speaks_its_join_phrase():
    """A plugin auto-join onto a chat with a persisted ``/voice off`` is adopted, then greets."""
    runner = Runner()
    adapter = runner.adapters['second']
    runner._voice_mode['second:discord:10'] = 'off'
    adapter._auto_tts_disabled_chats.add('10')
    assert await runner._acknowledge_voice_join(adapter, 1, source().to_dict(), restarted=False)
    assert runner.spoken == [('second', 'second', 1, 'join', None)]
    assert runner._voice_mode['second:discord:10'] == 'all' and runner.saved == 1


def _join_warnings(caplog):
    return [r.getMessage() for r in caplog.records
            if r.levelno == logging.WARNING and 'join acknowledgement' in r.getMessage()]


@pytest.mark.asyncio
@pytest.mark.parametrize('case,reason', [
    ('foreign_adapter', 'joining adapter does not deliver for chat 10'),
    ('no_call', 'chat 10 is not bound to an active voice call'),
    ('declined', 'the adapter did not play it'),
    ('raises', 'acknowledgement failed'),
    ('moved', 'the voice binding of guild 1 moved off chat 10'),
])
async def test_every_skipped_or_failed_join_ack_logs_warning_with_reason(caplog, case, reason):
    runner = Runner()
    adapter = runner.adapters['second']
    joining = runner.adapters['first'] if case == 'foreign_adapter' else adapter
    if case == 'no_call':
        adapter.voice_mixer_active = lambda guild: False

    async def declined(guild, event, **kwargs):
        return False

    async def raises(guild, event, **kwargs):
        raise RuntimeError('tts down')

    if case in ('declined', 'raises'):
        adapter.play_voice_event_ack = declined if case == 'declined' else raises
    if case == 'moved':
        @asynccontextmanager
        async def scope(origin):
            adapter._voice_text_channels[1] = 20
            yield
        runner._async_profile_scope_for_source = scope
    with caplog.at_level(logging.DEBUG, logger='gateway.run'):
        assert not await runner._acknowledge_voice_join(joining, 1, source().to_dict(), restarted=False)
    warnings = _join_warnings(caplog)
    assert len(warnings) == 1 and reason in warnings[0], warnings


@pytest.mark.asyncio
async def test_join_ack_asks_adapter_to_report_its_own_skips():
    runner = Runner()
    adapter = runner.adapters['second']
    seen = []

    async def speak(guild, event, **kwargs):
        seen.append(kwargs.get('report_skips'))
        return True

    adapter.play_voice_event_ack = speak
    assert await runner._acknowledge_voice_join(adapter, 1, source().to_dict(), restarted=True)
    assert await play_voice_event_ack(runner, source(), 'model_switch')
    assert seen == [True, None]  # routine events keep the adapter's old call signature


@pytest.mark.asyncio
async def test_routine_event_skips_stay_below_warning(caplog):
    runner = Runner()
    with caplog.at_level(logging.DEBUG, logger='gateway.run'):
        assert not await play_voice_event_ack(runner, source(chat='20'), 'model_switch')
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
    assert 'no active voice call is bound to chat 20' in caplog.text


@pytest.mark.asyncio
async def test_live_grok_voice_session_keeps_the_speaker(caplog):
    """Upstream's Grok Voice owns a live session's speaker (the tool-call ack already yields to it):
    an event ack in that guild is skipped, and a join says why."""
    runner = Runner()
    adapter = runner.adapters['second']
    adapter.voice_realtime_session = lambda guild: object()
    with caplog.at_level(logging.WARNING, logger='gateway.run'):
        assert not await play_voice_event_ack(runner, source(), 'cancellation')
        assert not await runner._acknowledge_voice_join(adapter, 1, source().to_dict(), restarted=False)
    assert runner.spoken == []
    assert _join_warnings(caplog) == ['Voice join acknowledgement skipped: Grok Voice speaks for the call in guild 1']
    adapter.voice_realtime_session = lambda guild: None
    assert await play_voice_event_ack(runner, source(), 'cancellation')


# -- The phrase catalog -----------------------------------------------------------------------

@pytest.mark.parametrize('event', sorted(catalog.EVENTS))
def test_event_catalog_and_fallback(event):
    config = dict(ack_enabled=True, event_acks_enabled=True, ack_phrases=['generic'])
    assert catalog.select_phrase(config, event, 3) == 'generic'
    key = catalog._CONFIG_KEYS[event][0]
    config[key] = ['specific']
    assert catalog.select_phrase(config, event, 3) == 'specific'
    for invalid in ('characters', [], [7], [''], ['valid', None]):
        config[key] = invalid
        assert catalog.select_phrase(config, event, 3) == 'generic'
    config['ack_phrases'] = 'invalid'
    assert catalog.select_phrase(config, event, 3, ['localized']) == 'localized'
    assert catalog.select_phrase(config, event, 3) is None


@pytest.mark.parametrize('count,expected', [(None, None), (0, None), (2, None), (3, 'resume')])
def test_resume_threshold_is_strict(count, expected):
    config = dict(ack_enabled=True, event_acks_enabled=True, ack_phrases=['resume'])
    assert catalog.select_phrase(config, 'session_resume', count) == expected
    config['session_resume_user_turn_threshold'] = 3
    assert catalog.select_phrase(config, 'session_resume', 3) is None
    assert catalog.select_phrase(config, 'session_resume', 4) == 'resume'
    config['session_resume_user_turn_threshold'] = 'bad'
    assert catalog.select_phrase(config, 'session_resume', 3) == 'resume'


def test_settings_preserve_defaults_and_platform_precedence(monkeypatch):
    monkeypatch.setattr(catalog, 'read_raw_config', lambda: {'discord': {'voice_fx': {
        'ack_phrases': ['legacy'], 'speech_gain': 0.5}}})
    first = catalog.load_voice_fx_config({'voice_fx': {'ack_phrases': ['first']}})
    second = catalog.load_voice_fx_config({'voice_fx': {'ack_phrases': ['second']}})
    legacy = catalog.load_voice_fx_config({})
    assert [catalog.select_phrase(c, 'tool_call') for c in (first, second, legacy)] == ['first', 'second', 'legacy']
    assert first['speech_gain'] == 0.5
    assert first['enabled'] is False
    assert catalog.select_phrase(first, 'join') is None
    assert catalog.select_phrase(first, 'busy') is None
    first['ack_enabled'] = False
    assert catalog.select_phrase(first, 'tool_call') is None
    assert catalog.select_phrase(second, 'unknown') is None


CATALOG = '''
schema_version: 2
defaults: {weight: 1, models: {include: ["*"]}}
acknowledgements:
  tool_call:
    groups:
      general: {phrases: ["[sarcastic] On it."]}
  busy:
    groups:
      general: {phrases: ["Still working; joined anyway."]}
  model_switch:
    groups:
      general: {phrases: ["You're on [name] now."]}
      smart:
        weight: 3
        models: {include: ["gpt-smart"]}
        phrases: ["[condescending] Smarter."]
      off: {enabled: false, phrases: ["never"]}
'''


def catalog_config(tmp_path, text=CATALOG, **extra):
    path = tmp_path / 'acknowledgements.yaml'
    path.write_text(text)
    return dict(ack_enabled=True, event_acks_enabled=True, ack_phrases=['generic'],
                phrase_catalog=catalog.load_phrase_catalog(path), **extra)


def test_catalog_filters_by_model_weights_groups_and_fills_name(tmp_path, monkeypatch):
    config = catalog_config(tmp_path)
    seen = {}
    monkeypatch.setattr(catalog.random, 'choices', lambda texts, weights: seen.update(zip(texts, weights)) or [texts[0]])
    assert catalog.select_phrase(config, 'model_switch', model='openai/gpt-smart') == "You're on gpt-smart now."
    assert seen == {"You're on [name] now.": 1.0, '[condescending] Smarter.': 3.0}
    seen.clear()
    catalog.select_phrase(config, 'model_switch', model='other')
    assert seen == {"You're on [name] now.": 1.0}


def test_catalog_tool_call_wins_and_keeps_audio_tags(tmp_path):
    config = catalog_config(tmp_path, busy_ack_phrases=['configured'])
    assert catalog.select_phrase(config, 'tool_call') == '[sarcastic] On it.'


def test_busy_join_reads_catalog_busy_and_its_own_config_key(tmp_path):
    config = catalog_config(tmp_path)
    assert catalog.select_phrase(config, 'busy') == 'Still working; joined anyway.'
    config.update(phrase_catalog={}, busy_ack_phrases=['tool'], busy_join_ack_phrases=['joined busy'])
    assert catalog.select_phrase(config, 'busy') == 'joined busy'
    assert catalog.select_phrase(config, 'tool_call') == 'tool'  # legacy key keeps the tool-call ack
    config['event_acks_enabled'] = False
    assert catalog.select_phrase(config, 'busy') is None
    assert catalog.select_phrase(config, 'tool_call') == 'tool'


GLOBS = '''
schema_version: 2
acknowledgements:
  model_switch:
    groups:
      smart: {models: {include: ["gpt-*-sol", "Claude-Opus-*"]}, phrases: ["smart"]}
      dumb: {models: {include: ["*-luna", "*flash*"], exclude: ["gemini-*"]}, phrases: ["dumb"]}
      exact: {models: {include: ["grok-4"]}, phrases: ["exact"]}
'''


@pytest.mark.parametrize('model,expected', [
    ('openai/gpt-5.5-sol', 'smart'), ('anthropic/claude-opus-5-5', 'smart'), ('gpt-5-luna', 'dumb'),
    ('some-flash-lite', 'dumb'), ('gemini-2.5-flash', 'generic'), ('grok-4', 'exact'),
    ('grok-4-fast', 'generic'), ('gpt-5.5-sol-preview', 'generic')])
def test_catalog_model_globs(tmp_path, model, expected):
    config = catalog_config(tmp_path, GLOBS)
    assert catalog.select_phrase(config, 'model_switch', model=model) == expected


def test_missing_catalog_event_or_model_name_uses_config_lists(tmp_path):
    config = catalog_config(tmp_path, join_ack_phrases=['joined'])
    assert catalog.select_phrase(config, 'join') == 'joined'
    # [name] phrases need a model; with none and no other match, config lists apply.
    assert catalog.select_phrase(config, 'model_switch') == 'generic'
    config['event_acks_enabled'] = False
    assert catalog.select_phrase(config, 'model_switch', model='gpt-smart') is None


@pytest.mark.parametrize('text', ['[unclosed', 'schema_version: 1\nacknowledgements: {}', '- a list',
                                  'schema_version: 2\nacknowledgements:\n  join:\n    groups:\n'
                                  '      g: {weight: heavy, phrases: [hi]}'])
def test_malformed_catalog_logs_and_falls_back(tmp_path, caplog, text):
    config = catalog_config(tmp_path, text)
    assert config['phrase_catalog'] == {}
    assert 'Ignoring voice acknowledgement catalog' in caplog.text
    assert catalog.select_phrase(config, 'tool_call') == 'generic'


def test_missing_catalog_file_is_silent(tmp_path, caplog):
    assert catalog.load_phrase_catalog(tmp_path / 'absent.yaml') == {}
    assert not caplog.text


def _profile_home(tmp_path, monkeypatch, text=CATALOG):
    (tmp_path / 'voice').mkdir(exist_ok=True)
    (tmp_path / 'voice' / 'acknowledgements.yaml').write_text(text)
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(catalog, 'read_raw_config', dict)
    return tmp_path / 'voice' / 'acknowledgements.yaml'


def test_adapter_reads_its_profile_catalog_once_at_construction(tmp_path, monkeypatch):
    path = _profile_home(tmp_path, monkeypatch)
    adapter = native.DiscordAdapter(PlatformConfig(enabled=True, token='fake'))
    assert catalog.select_phrase(adapter._voice_fx_cfg, 'tool_call') == '[sarcastic] On it.'
    path.write_text(CATALOG.replace('[sarcastic] On it.', 'edited'))
    assert catalog.select_phrase(adapter._voice_fx_cfg, 'tool_call') == '[sarcastic] On it.'


# The live profile catalogs' shape (schema 2, commented header, ``defaults`` with a ``voice`` block of
# nulls, all seven events, a ``general`` group per event, and model-glob ``smart``/``dumb`` groups with
# weights for ``model_switch``); the phrases are stand-ins.
LIVE_SHAPE = '''
# Standalone, profile-scoped voice acknowledgement catalog.
#
# Expanded phrase form:
#   - text: "Phrase text"
#     weight: 2

schema_version: 2
profile: default

defaults:
  enabled: true
  weight: 1
  models:
    include: ["*"]
    exclude: []
  voice:
    style: null
    stability: null
    speed: null

acknowledgements:
  # Hermes config.yaml key: ack_phrases
  tool_call:
    groups:
      general:
        phrases:
          - "Tool one."
          - "Tool two."
  cancellation:
    groups:
      general:
        phrases:
          - "Cancel one."
          - "[playful announcement] Cancel two!"
  model_switch:
    groups:
      general:
        phrases:
          - "[name] it is."
          - "Here's [excited] [name]!"
      smart:
        models:
          include: ["gpt-*-sol", "gpt-*-astra", "claude-opus-*", "claude-fable-*", "claude-mythos-*"]
        weight: 3
        phrases:
          - "Smart one."
      dumb:
        models:
          include: ["*-luna", "*-terra", "claude-haiku-*", "*flash*", "*-mini"]
        weight: 3
        phrases:
          - "[ditzy] Dumb one."
          - "[sarcastic] Lobotomy complete. [name]"
  join:
    groups:
      general:
        phrases:
          - "Join one."
  busy:
    groups:
      general:
        phrases:
          - "Busy one."
  restart_join:
    groups:
      general:
        phrases:
          - "Restart one."
  session_resume:
    groups:
      general:
        phrases:
          - "Resume one."
'''


def test_live_catalog_shape_parses_for_every_event(tmp_path, monkeypatch):
    _profile_home(tmp_path, monkeypatch, LIVE_SHAPE)
    config = catalog.load_voice_fx_config({})
    assert set(config['phrase_catalog']) == catalog.EVENTS
    config.update(event_acks_enabled=True)
    for event in sorted(catalog.EVENTS - {'model_switch'}):
        phrases = {text for text, *_ in config['phrase_catalog'][event]}
        assert catalog.select_phrase(config, event, user_turn_count=5) in phrases, event
    smart = config['phrase_catalog']['model_switch']
    assert ('Smart one.', 3.0, ["gpt-*-sol", "gpt-*-astra", "claude-opus-*", "claude-fable-*", "claude-mythos-*"],
            []) in smart
    for _ in range(20):
        assert catalog.select_phrase(config, 'model_switch', model='anthropic/claude-opus-5-5') in {
            'claude-opus-5-5 it is.', 'Here\'s [excited] claude-opus-5-5!', 'Smart one.'}
        assert catalog.select_phrase(config, 'model_switch', model='gpt-6-luna') in {
            'gpt-6-luna it is.', 'Here\'s [excited] gpt-6-luna!', '[ditzy] Dumb one.',
            '[sarcastic] Lobotomy complete. gpt-6-luna'}


# -- Adapter playback of a catalog event -------------------------------------------------------

def _speaking_adapter(monkeypatch, **fx):
    adapter = native.DiscordAdapter(PlatformConfig(enabled=True, token='fake'))
    adapter._voice_fx_cfg.update(ack_enabled=True, event_acks_enabled=True, **fx)
    adapter._voice_text_channels = {1: 10}
    adapter._reset_voice_timeout = MagicMock()
    adapter._lead_silence_bytes = lambda: b''
    adapter._playback_timeout_for_audio = AsyncMock(return_value=5.0)
    return adapter


@pytest.mark.asyncio
@pytest.mark.parametrize('change,plays', [('none', True), ('binding', False), ('mixer', False), ('speech', False)])
async def test_playback_rechecks_binding_after_synthesis(tmp_path, monkeypatch, change, plays):
    adapter = _speaking_adapter(monkeypatch, join_ack_phrases=['joined'])
    mixer = MagicMock(speech_active=False)
    adapter._voice_mixers = {1: mixer}
    path = tmp_path / 'speech.mp3'
    entered, release = asyncio.Event(), asyncio.Event()
    spoken = []

    async def run_thread(fn, *args, **kwargs):
        if kwargs:
            spoken.append(kwargs['text'])
            entered.set()
            await release.wait()
            path.write_bytes(b'fake')
            return json.dumps({'success': True, 'file_path': str(path)})
        return b'pcm'

    monkeypatch.setattr(native.asyncio, 'to_thread', run_thread)
    monkeypatch.setattr(native, '_voice_mixer_module', lambda: SimpleNamespace(decode_to_pcm=lambda p: b'pcm'))
    task = asyncio.create_task(adapter.play_voice_event_ack(1, 'join'))
    await asyncio.wait_for(entered.wait(), 5)
    if change == 'binding':
        adapter._voice_text_channels[1] = 20
    if change == 'mixer':
        adapter._voice_mixers[1] = MagicMock(speech_active=False)
    if change == 'speech':
        mixer.speech_active = True
    release.set()
    assert await task is plays
    assert spoken == ['joined']
    assert mixer.play_speech.called is plays
    assert not path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize('event,synthesizes', [('cancellation', False), ('busy', False), ('tool_call', True)])
async def test_event_ack_skips_live_speech_but_tool_call_keeps_layering(monkeypatch, event, synthesizes):
    adapter = _speaking_adapter(monkeypatch)
    adapter._voice_mixers = {1: MagicMock(speech_active=True)}
    calls = []

    async def run_thread(fn, *args, **kwargs):
        calls.append(fn)
        return json.dumps({'success': False})

    monkeypatch.setattr(native.asyncio, 'to_thread', run_thread)
    assert await adapter.play_ack_in_voice(1, event=event) is False
    assert bool(calls) is synthesizes


@pytest.mark.asyncio
@pytest.mark.parametrize('report', [True, False])
async def test_join_ack_reports_why_it_did_not_play(monkeypatch, caplog, report):
    adapter = _speaking_adapter(monkeypatch, join_ack_phrases=['joined'])
    adapter._voice_mixers = {1: MagicMock(speech_active=False)}

    async def run_thread(fn, *args, **kwargs):
        return json.dumps({'success': False, 'error': 'ElevenLabs request failed'})

    monkeypatch.setattr(native.asyncio, 'to_thread', run_thread)
    with caplog.at_level(logging.DEBUG, logger=native.logger.name):
        assert await adapter.play_voice_event_ack(1, 'join', report_skips=report) is False
        adapter._voice_fx_cfg['ack_enabled'] = False
        assert await adapter.play_voice_event_ack(1, 'join', report_skips=report) is False
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    if report:
        assert len(warnings) == 2
        assert 'text-to-speech failed: ElevenLabs request failed' in warnings[0]
        assert 'ack_enabled is off' in warnings[1]
    else:
        assert warnings == [] and 'ack_enabled is off' in caplog.text


@pytest.mark.asyncio
async def test_event_ack_pauses_receiver_until_its_speech_drains(tmp_path, monkeypatch):
    """Upstream pauses the receiver while an ack plays (the mixer output loops back through the
    user's speakers). A catalog event ack takes the same path: paused before its speech starts,
    resumed once it drained, so the bot never hears its own 'Stopped.' as a new turn."""
    adapter = _speaking_adapter(monkeypatch, cancellation_ack_phrases=['Stopped.'])
    receiver = MagicMock()
    adapter._voice_receivers[1] = receiver
    order = []

    class _Mixer:
        playing = 0  # polls left that report the queued speech still playing

        def play_speech(self, *a, **k):
            order.append('play_speech')
            self.playing = 2

        @property
        def speech_active(self):
            order.append('poll')
            self.playing = max(0, self.playing - 1)
            return self.playing > 0

    adapter._voice_mixers = {1: _Mixer()}
    receiver.pause.side_effect = lambda: order.append('pause')
    receiver.resume.side_effect = lambda: order.append('resume')
    spoken = []

    def fake_tts(text, output_path):
        spoken.append(text)
        with open(output_path, 'wb') as fh:
            fh.write(b'mp3')
        return json.dumps({'success': True, 'file_path': output_path})

    monkeypatch.setattr('tools.tts_tool.text_to_speech_tool', fake_tts)
    monkeypatch.setattr(native, '_voice_mixer_module', lambda: SimpleNamespace(decode_to_pcm=lambda p: b'pcm'))
    monkeypatch.setattr('tempfile.gettempdir', lambda: str(tmp_path))
    assert await adapter.play_voice_event_ack(1, 'cancellation') is True
    assert spoken == ['Stopped.']
    # Two idle checks (before synthesis, before playing), then pause -> speak -> drain -> resume.
    assert order == ['poll', 'poll', 'pause', 'play_speech', 'poll', 'poll', 'resume']
