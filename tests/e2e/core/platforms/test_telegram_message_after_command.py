"""A plain message sent right after a ``/command`` gets its own turn: in a private chat (cold, then
warm) and in a group, where ``@bot /status`` reaches the text handler and its batch buffer.
REAL gateway + adapter against the Bot API stand-in."""

from __future__ import annotations

import pytest

from tests.e2e.core.platforms._drv_telegram import TelegramDriver
from tests.e2e.core.platforms._helpers import Director, GatewayUnderTest
from tests.fakes.fake_llm_provider import FakeLLMServer, Text
from tests.fakes.platforms._standin import wait_until

pytestmark = [pytest.mark.spawns_gateway_lookalike, pytest.mark.platforms("posix")]


def test_message_right_after_status_is_answered(tmp_path) -> None:
    drv, director = TelegramDriver(), Director()
    drv.start()
    llm = FakeLLMServer(director)
    llm.start()
    gw = GatewayUnderTest(tmp_path / "rig", llm_base_url=llm.base_url, config=drv.gateway_config(),
                          env=drv.gateway_env(), ready=drv.connected)

    def send(token: str, text: str) -> str:
        return (drv.group(text, mention=True) if token == "group" else drv.dm(text)).chat_id

    try:
        gw.start()
        for token, statuses in (("cold", 1), ("warm", 2), ("group", 1)):
            director.script(token, Text(f"answer{token}"))
            send(token, "/status")
            chat = send(token, f"right after [in:{token}]")
            wait_until(lambda: any(f"answer{token}" in v.text for v in drv.visible(chat)),
                       f"{token}: the message after /status was answered", on_timeout=gw.tail)
            wait_until(lambda: sum("Session ID" in v.text for v in drv.visible(chat)) == statuses,
                       f"{token}: /status was answered", on_timeout=drv.describe)
            gw.wait_idle()
    finally:
        gw.stop()
        llm.stop()
        drv.stop()
