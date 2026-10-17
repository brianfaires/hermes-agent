"""Bounded source-only release import compatibility check; isolated test home."""
import importlib
from pathlib import Path
import sys

root = Path(sys.argv[1]).resolve()
for name in (
    "tools.tts_text_normalize", "tools.tts_streaming", "tools.tts_tool",
    "gateway.platforms.base", "gateway.streaming_tts_consumer",
):
    module = importlib.import_module(name)
    assert module.__file__ is not None
    path = Path(module.__file__).resolve()
    assert path.is_relative_to(root), (name, path, root)
    print(f"{name}: {path}")
print("IMPORT_COMPATIBILITY_PASS")
