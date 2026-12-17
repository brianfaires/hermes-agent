"""Spoken conversation survives serialization, the typed summarizer request and deterministic recovery."""
import copy
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

# Settle native update recovery before the per-test live-home I/O guard.
import hermes_bootstrap

from agent.context_compressor import ContextCompressor

_AUDIO_PLACEHOLDER = 'generated audio'


def _compressor(**kwargs):
    return ContextCompressor(model='test/model', quiet_mode=True, config_context_length=131072, **kwargs)


def _turns(text, shape):
    function = {'name': 'text_to_speech', 'arguments': json.dumps({
        'text': text, 'output_path': '/synthetic/delivery-only.wav'})}
    call = {'id': 'speech', 'type': 'function', 'function': function}
    if shape == 'object':
        call = SimpleNamespace(id='speech', type='function', function=SimpleNamespace(**function))
    return [{'role': 'assistant', 'content': '', 'tool_calls': [call]},
            {'role': 'tool', 'tool_call_id': 'speech',
             'content': 'MEDIA:/synthetic/delivery-only.wav duration=999'}]


def _summarizer_request(turns):
    compressor = _compressor(tail_mode='lean')
    resp = MagicMock()
    resp.choices = [MagicMock()]
    resp.choices[0].message.content = '## Historical Task Snapshot\nDone.'
    with patch('agent.context_compressor.call_llm', return_value=resp) as mock_call:
        assert compressor._generate_summary(turns) is not None
    return mock_call.call_args.kwargs['messages']


@pytest.mark.parametrize('shape', ['dict', 'object'])
def test_long_spoken_arguments_survive_pruning_and_serialization(shape):
    compressor = _compressor()
    speech = 'A spoken start. ' + 'ordinary speech ' * 150 + ' Crucial spoken ending.'
    turns = _turns(speech, shape)
    before = copy.deepcopy(turns)
    pruned, _ = compressor._prune_old_tool_results(turns, protect_tail_count=0)
    serialized = compressor._serialize_for_summary(pruned)
    assert speech in serialized
    assert '/synthetic/delivery-only.wav' not in serialized
    assert 'duration=999' not in serialized
    assert _AUDIO_PLACEHOLDER not in serialized
    assert turns == before


def test_typed_summarizer_request_carries_speech_without_delivery_artifacts():
    """The lean LLM path rebuilds tool calls from the turns; speech must arrive as assistant text."""
    speech = 'We picked the amber route, then the ridge.'
    turns = [{'role': 'user', 'content': 'Which route?'}, *_turns(speech, 'dict'),
             {'role': 'user', 'content': 'LATER ask after the spoken reply'}]
    messages = _summarizer_request(turns)
    request = json.dumps(messages)
    assistant_text = '\n'.join(m.get('content') or '' for m in messages if m['role'] == 'assistant')
    assert speech in assistant_text
    assert request.count('amber route') == 1
    assert 'delivery-only.wav' not in request
    assert 'duration=999' not in request
    assert _AUDIO_PLACEHOLDER not in request
    # Every rebuilt call still has exactly one result, and later turns keep their real roles.
    call_ids = [tc['id'] for m in messages for tc in m.get('tool_calls') or ()]
    result_ids = [m['tool_call_id'] for m in messages if m['role'] == 'tool']
    assert sorted(call_ids) == sorted(result_ids)
    assert any(m['content'] == 'LATER ask after the spoken reply' for m in messages if m['role'] == 'user')


def test_fallback_keeps_speech_without_artifacts_and_visible_duplicate():
    compressor = _compressor()
    turns = [{'role': 'user', 'content': 'Remember the blue plan.'}, *_turns('We chose the blue plan.', 'dict')]
    fallback = compressor._build_static_fallback_summary(turns, reason='synthetic unavailable provider')
    assert 'We chose the blue plan.' in fallback
    assert 'delivery-only.wav' not in fallback
    assert 'duration=999' not in fallback
    assert _AUDIO_PLACEHOLDER not in fallback
    turns[1]['content'] = 'We chose the **blue** plan.'
    serialized = compressor._serialize_for_summary(turns)
    assert '[Spoken assistant output]' not in serialized
    assert 'We chose the **blue** plan.' in serialized


def test_mixed_tool_call_speech_survives_beyond_the_recent_fallback_tail():
    compressor = _compressor()
    turns = _turns('We chose the violet plan.', 'dict')
    turns[0]['tool_calls'].append({'id': 'work', 'type': 'function', 'function': {
        'name': 'terminal', 'arguments': json.dumps({'command': 'echo done'})}})
    turns.append({'role': 'tool', 'tool_call_id': 'work', 'content': 'done'})
    turns.extend({'role': 'user', 'content': f'Later note {i}.'} for i in range(10))
    fallback = compressor._build_static_fallback_summary(turns, reason='synthetic unavailable provider')
    assert 'We chose the violet plan.' in fallback
    assert 'delivery-only.wav' not in fallback


def test_unparseable_speech_arguments_keep_the_native_rendering():
    compressor = _compressor()
    turns = _turns('unused', 'dict')
    turns[0]['tool_calls'][0]['function']['arguments'] = '{"text": "cut mid sentence'
    serialized = compressor._serialize_for_summary(turns)
    assert '[Spoken assistant output]' not in serialized
    assert 'cut mid sentence' in serialized
    assert 'duration=999' not in serialized


def test_failed_synthesis_keeps_its_error_in_both_paths():
    """A failed delivery is not spoken conversation: its error stays visible to the summary and fallback."""
    compressor = _compressor()
    turns = [{'role': 'user', 'content': 'Say it.'}, *_turns('We chose the teal plan.', 'dict')]
    turns[2]['content'] = json.dumps({'success': False, 'error': 'ElevenLabs quota exceeded for this key'})
    serialized = compressor._serialize_for_summary(turns)
    fallback = compressor._build_static_fallback_summary(turns, reason='synthetic unavailable provider')
    assert 'quota exceeded' in serialized
    assert 'quota exceeded' in fallback
    assert '[spoken audio delivery omitted]' not in serialized


def test_voice_lookup_results_and_extra_speech_arguments_keep_the_native_rendering():
    """``find_voices`` (no spoken text) keeps its result; a spoken call keeps ``voice_id`` but not its text."""
    compressor = _compressor()
    turns = _turns('We chose the coral plan.', 'dict')
    turns[0]['tool_calls'][0]['function']['arguments'] = json.dumps({
        'text': 'We chose the coral plan.', 'voice_id': 'voice-amber-7', 'output_path': '/synthetic/x.wav'})
    turns[0]['tool_calls'].append({'id': 'lookup', 'type': 'function', 'function': {
        'name': 'text_to_speech', 'arguments': json.dumps({'find_voices': 'calm'})}})
    turns.append({'role': 'tool', 'tool_call_id': 'lookup', 'content': 'voices: Juniper-calm (id juniper-3)'})
    serialized = compressor._serialize_for_summary(turns)
    assert 'voice-amber-7' in serialized
    assert 'Juniper-calm' in serialized
    assert serialized.count('coral plan') == 1
    assert '/synthetic/x.wav' not in serialized
    fallback = compressor._build_static_fallback_summary(turns, reason='synthetic unavailable provider')
    assert 'We chose the coral plan.' in fallback


def test_speech_after_an_unterminated_reasoning_block_survives():
    compressor = _compressor()
    turns = _turns('The violet plan is ready.', 'dict')
    turns[0]['content'] = '<think>still weighing the options'
    serialized = compressor._serialize_for_summary(turns)
    assert 'The violet plan is ready.' in serialized
    assert 'still weighing' not in serialized


def test_spoken_text_is_still_redacted():
    secret = 'sk-' + 'Q7x9' * 8
    turns = [{'role': 'user', 'content': 'Read me the key.'}, *_turns(f'The key is {secret} for now.', 'dict'),
             {'role': 'user', 'content': 'Thanks.'}]
    request = json.dumps(_summarizer_request(turns))
    fallback = _compressor()._build_static_fallback_summary(turns, reason='synthetic unavailable provider')
    assert 'The key is' in request and 'The key is' in fallback
    assert secret not in request
    assert secret not in fallback


@pytest.mark.parametrize('visible,speech', [
    ('Balance: 5', 'Balance: -5'),
    ('Balance: -5', 'Balance: +5'),
    ('Version 1.5', 'Version 1 5'),
    ('Rule x < y', 'Rule x > y'),
    ('Identifier alpha', 'Identifier ALPHA'),
    ('Value 5', 'Value 5!'),
    ('Factorial: n', 'Factorial: n!'),
])
def test_distinct_spoken_values_are_not_treated_as_visible_duplicates(visible, speech):
    compressor = _compressor()
    turns = _turns(speech, 'dict')
    turns[0]['content'] = visible
    serialized = compressor._serialize_for_summary(turns)
    assert '[Spoken assistant output]' in serialized
    assert speech in serialized
    fallback = compressor._build_static_fallback_summary(turns, reason='synthetic unavailable provider')
    assert speech in fallback
