"""The ``text_to_speech`` tool hands the provider a short slash command as words ("slash stop"), so
a spoken reply that names one ("Say `/stop` to cut me off.") is read aloud, while a file path in
the same text stays silent (speech/synthesis/text_normalize.py; the shared corpus is pinned in
tests/speech/test_tts_identifier_speech.py)."""

import json


def _spoken_by_provider(text, tmp_path, monkeypatch) -> str:
    sent = []

    def fake_openai(chunk, out, cfg, **_kw):
        sent.append(chunk)
        with open(out, "wb") as f:
            f.write(b"\x00")
        return out

    monkeypatch.setattr("tools.tts_tool._generate_openai_tts", fake_openai)
    monkeypatch.setattr("tools.tts_tool._load_tts_config", lambda: {"provider": "openai"})
    from tools.tts_tool import text_to_speech_tool
    result = json.loads(text_to_speech_tool(text=text, output_path=str(tmp_path / "out.mp3")))
    assert result["success"] is True
    return "".join(sent)


def test_a_named_slash_command_reaches_the_provider_as_words(tmp_path, monkeypatch):
    assert _spoken_by_provider("Say `/stop` to cut me off.", tmp_path, monkeypatch) == \
        "Say slash stop to cut me off."


def test_a_path_next_to_a_command_stays_silent(tmp_path, monkeypatch):
    spoken = _spoken_by_provider("Run /new, then read /tmp/build/out.log.", tmp_path, monkeypatch)
    assert "slash new" in spoken
    assert "/tmp" not in spoken and "out.log" not in spoken and "slash tmp" not in spoken
