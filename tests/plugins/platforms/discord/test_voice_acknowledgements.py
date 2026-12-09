"""Catalogs exercise real selection and native playback with offline synthesis/PCM fakes."""
import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from gateway.config import PlatformConfig
from plugins.platforms.discord import adapter as native
from plugins.platforms.discord import voice_acknowledgements as catalog


@pytest.mark.parametrize('event', sorted(catalog.EVENTS))
def test_event_catalog_and_fallback(event, monkeypatch):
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


@pytest.mark.asyncio
@pytest.mark.parametrize('change,plays', [('none', True), ('binding', False), ('mixer', False), ('speech', False)])
async def test_playback_rechecks_binding_after_synthesis(tmp_path, monkeypatch, change, plays):
    adapter = native.DiscordAdapter(PlatformConfig(enabled=True, token='fake'))
    adapter._voice_fx_cfg.update(ack_enabled=True, event_acks_enabled=True, join_ack_phrases=['joined'])
    mixer = MagicMock(speech_active=False)
    adapter._voice_mixers = {1: mixer}
    adapter._voice_text_channels = {1: 10}
    adapter._reset_voice_timeout = MagicMock()
    adapter._lead_silence_bytes = lambda: b''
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
    adapter = native.DiscordAdapter(PlatformConfig(enabled=True, token='fake'))
    adapter._voice_fx_cfg.update(ack_enabled=True, event_acks_enabled=True)
    adapter._voice_mixers = {1: MagicMock(speech_active=True)}
    adapter._voice_text_channels = {1: 10}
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
    adapter = native.DiscordAdapter(PlatformConfig(enabled=True, token='fake'))
    adapter._voice_fx_cfg.update(ack_enabled=True, event_acks_enabled=True, join_ack_phrases=['joined'])
    adapter._voice_mixers = {1: MagicMock(speech_active=False)}
    adapter._voice_text_channels = {1: 10}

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
async def test_join_ack_without_runner_logs_warning(caplog):
    adapter = native.DiscordAdapter(PlatformConfig(enabled=True, token='fake'))
    adapter.gateway_runner = None
    with caplog.at_level(logging.WARNING, logger=native.logger.name):
        assert await adapter.acknowledge_voice_join(1, source={}) is False
    assert 'no gateway runner is attached' in caplog.text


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


def test_settings_load_profile_catalog(monkeypatch, tmp_path):
    (tmp_path / 'voice').mkdir()
    (tmp_path / 'voice' / 'acknowledgements.yaml').write_text(CATALOG)
    monkeypatch.setattr(catalog, 'get_hermes_home', lambda: tmp_path)
    monkeypatch.setattr(catalog, 'read_raw_config', dict)
    config = catalog.load_voice_fx_config({})
    assert catalog.select_phrase(config, 'tool_call') == '[sarcastic] On it.'
