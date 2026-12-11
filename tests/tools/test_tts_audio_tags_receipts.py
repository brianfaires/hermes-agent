"""Exclusive receipt contract across concurrent interpreters and process restart."""

import multiprocessing
import os
from unittest.mock import patch

import httpx

from tests.tools import test_tts_audio_tags as _shared
from tests.tools.test_tts_audio_tags import occurrence, subscription_response, synthetic_credentials

# Re-bind the shared fixture by assignment: importing it trips F811 on every test argument.
pilot = _shared.pilot


def _attempt(config, home, barrier, results):
    from tools.tts_audio_tags import annotate_single

    os.environ["HERMES_HOME"] = home
    os.environ["HERMES_PROFILE"] = "default"
    calls = []

    def handle(request):
        calls.append(str(request.url))
        return subscription_response()

    with patch("hermes_cli.auth_codex.resolve_codex_runtime_credentials", return_value=synthetic_credentials()), patch(
            "httpx.AsyncHTTPTransport", side_effect=lambda **kwargs: httpx.MockTransport(handle)):
        with occurrence():
            barrier.wait(timeout=15)
            result = annotate_single("Hello.", config, provider="elevenlabs", max_length=5000)
    results.put((result, len(calls)))


def _run_processes(context, count, config, home):
    barrier = context.Barrier(count)
    results = context.Queue()
    processes = [context.Process(target=_attempt, args=(config, home, barrier, results)) for _ in range(count)]
    try:
        for process in processes:
            process.start()
        for process in processes:
            process.join(timeout=15)
            assert process.exitcode == 0
        return [results.get(timeout=5) for _ in processes]
    finally:
        for process in processes:
            if process.is_alive():
                process.kill()
                process.join(timeout=5)
        results.close()
        results.join_thread()


def test_exclusive_receipt_survives_concurrency_and_restart(pilot):
    from hermes_constants import get_hermes_home

    config = pilot[0]
    home = get_hermes_home()
    context = multiprocessing.get_context("spawn")
    results = _run_processes(context, 2, config, str(home))
    assert sorted(results) == [("Hello.", 0), ("[curious] Hello.", 1)]
    assert _run_processes(context, 1, config, str(home)) == [("Hello.", 0)]
    receipts = list((home / "cache" / "audio-tag-attempts").iterdir())
    assert len(receipts) == 1
    assert len(receipts[0].name) == 64
    assert receipts[0].read_bytes() == b""
