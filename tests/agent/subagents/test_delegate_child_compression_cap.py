"""``delegation.compression_threshold_tokens`` is the prompt size subagents compact at, in place
of the profile's trigger: off by default, and its value is validated rather than coerced.

Default off: a 1M-window child compacts at the same 0.50 x window as its parent (500K). A replay of a
1,393-agent run put 200K-400K caps within 5% of each other once cache prefixes are intact, and every
compaction is a chance to lose detail, so the key is opt-in. The validation matters because YAML
``true`` coerces to int 1 (a one-token trigger) and ``"200k"`` would silently read as unset.
"""
from types import SimpleNamespace

from agent.context_compressor import ContextCompressor
from agent.subagents.spawn import _apply_child_compression_cap, _child_compression_cap_tokens


def _child(window=1_000_000, threshold=0.50, cap=None):
    cc = ContextCompressor(model="anthropic/claude-fable-5.1", threshold_percent=threshold,
                           config_context_length=window, threshold_tokens_cap=cap)
    return SimpleNamespace(context_compressor=cc)


def test_unset_keeps_the_profiles_trigger():
    child = _child()
    _apply_child_compression_cap(child, {})
    assert child.context_compressor.threshold_tokens == 500_000
    _apply_child_compression_cap(child, {"compression_threshold_tokens": 0})
    assert child.context_compressor.threshold_tokens == 500_000


def test_subagents_compact_at_their_own_point_earlier_or_later_than_the_profile():
    for profile_cap, point in ((None, 300_000), (150_000, 200_000), (500_000, 700_000)):
        child = _child(cap=profile_cap)
        _apply_child_compression_cap(child, {"compression_threshold_tokens": point})
        assert child.context_compressor.threshold_tokens == point
    small = _child(window=128_000)
    _apply_child_compression_cap(small, {"compression_threshold_tokens": 200_000})
    assert small.context_compressor.threshold_tokens < 128_000  # still fires inside a smaller window


def test_config_values_are_validated_not_coerced():
    """Independent-review witnesses: YAML ``true`` -> int 1 (a one-token trigger) and ``"200k"`` -> silently
    disabled. Both are ignored with a warning; the child keeps the ratio trigger."""
    for bad in (True, "200k", 5, 15_999, -1, 1.5):
        assert _child_compression_cap_tokens(bad) is None, bad
    for off in (None, 0, False):
        assert _child_compression_cap_tokens(off) is None
    assert _child_compression_cap_tokens(16_000) == 16_000
    assert _child_compression_cap_tokens(300_000.0) == 300_000
    child = _child()
    _apply_child_compression_cap(child, {"compression_threshold_tokens": True})
    assert child.context_compressor.threshold_tokens == 500_000
