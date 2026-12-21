"""Who hears about a gateway restart: the initiator's Telegram home plus the chats a person is in.

Restart, shutdown and back-online notices used to reach every served profile's home channel on every
platform, so one host restart posted a pair of notices per profile and platform. They now reach only:

- the Telegram home channel of the profile that initiated the stop: the profile that sent ``/restart``,
  or the one ``hermes gateway restart`` recorded (``--initiator``, else the invoking profile). An
  unknown initiator (crash, supervisor, host) falls back to the launch profile's Telegram home, and
  only when no active chat below was told;
- every chat, on any served profile and platform, where a person took a turn in the last
  ``HUMAN_TURN_WINDOW_SECONDS``. Bot authors, internal events (kanban pings, wakes, background-process
  notices) and machine ingress (webhooks, API server) are not human turns.

The shutdown pass picks the audience once; it is persisted in the planned-restart marker
(``gateway.restart_notice``) so the next boot says "back online" to exactly the chats that were told
the gateway was going down, and re-seeds its human-turn memory from it.
"""

from __future__ import annotations

import json
import logging
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Optional

from agent.i18n import t
from gateway.config import Platform
from utils import atomic_json_write

logger = logging.getLogger("gateway.run")

HUMAN_TURN_WINDOW_SECONDS = 20 * 60
# Long enough for a restart that waits out a full drain; a refused restart's record then expires.
INITIATOR_TTL_SECONDS = 60 * 60
INITIATOR_FILENAME = ".restart_initiator.json"
_MACHINE_INGRESS = frozenset({Platform.LOCAL, Platform.API_SERVER, Platform.WEBHOOK, Platform.MSGRAPH_WEBHOOK})


def initiator_path(home: Path) -> Path:
    return home / INITIATOR_FILENAME


def record_restart_initiator(profile: str, home: Path) -> None:
    """Name the profile asking the gateway in *home* to restart; never blocks the restart."""
    try:
        atomic_json_write(initiator_path(home), {"profile": profile, "requested_at": time.time()}, indent=None)
    except Exception:  # health: allow BLE001 -- an unwritable home costs the attribution, not the restart
        logger.debug("Could not record the restart initiator", exc_info=True)


def read_restart_initiator(home: Path, *, consume: bool = False) -> Optional[str]:
    """The initiator recorded in the last ``INITIATOR_TTL_SECONDS``, else None (unknown)."""
    path = initiator_path(home)
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        data = None
    if consume:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.debug("Could not drop the restart initiator record", exc_info=True)
    if not isinstance(data, dict):
        return None
    profile, requested_at = data.get("profile"), data.get("requested_at")
    if not isinstance(profile, str) or not profile.strip() or not isinstance(requested_at, (int, float)):
        return None
    if not 0 <= time.time() - requested_at <= INITIATOR_TTL_SECONDS:
        return None
    return profile.strip()


def recorded_recipients(marker: Path) -> dict:
    """The recipients (``_restart_marker_fields``) a stopping gateway already wrote into the
    planned-restart *marker*, for a later CLI stamp to keep."""
    try:
        data = json.loads(marker.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return {k: data[k] for k in ("initiator", "targets", "human_turns") if isinstance(data, dict) and k in data}


def is_human_turn(source: Any) -> bool:
    """True for an admitted inbound message a person wrote in a chat the gateway can answer."""
    return (source is not None and not getattr(source, "is_bot", False)
            and getattr(source, "platform", None) not in _MACHINE_INGRESS
            and bool(getattr(source, "chat_id", None)))


def target_payload(source: Any) -> dict:
    """JSON routing info for one chat, enough for a later process to reach it through the same bot."""
    # ``getattr``: hand-built and restored sources (fixtures, internal events) may lack optional fields.
    platform = getattr(source, "platform", None)
    data = {"platform": platform.value if platform else None,
            "chat_id": str(source.chat_id), "chat_type": getattr(source, "chat_type", None)}
    if getattr(source, "delivered_via_upstream_relay", False) is True:
        data["delivered_via_upstream_relay"] = True
        data.update({k: getattr(source, k) for k in ("user_id", "scope_id") if getattr(source, k, None)})
    optional = (("thread_id", getattr(source, "thread_id", None)), ("profile", getattr(source, "profile", None)))
    data.update({k: v for k, v in optional if v})
    return data


def _home_payload(profile: Optional[str], platform: Platform, home: Any) -> dict:
    data = {"platform": platform.value, "chat_id": str(home.chat_id), "home": True}
    optional = (("thread_id", home.thread_id), ("profile", profile),
                ("user_id", getattr(home, "user_id", None)), ("scope_id", getattr(home, "scope_id", None)))
    data.update({k: v for k, v in optional if v})
    return data


class GatewayRestartAudienceMixin:
    """Human-turn memory, the stop's notice audience, and its shutdown and back-online sends.

    First in ``GatewayRunner``'s bases: ``_notify_active_sessions_of_shutdown`` and
    ``_replay_pending_planned_restart_notification`` override upstream's home-channel broadcasts in
    ``run_shutdown.py`` and ``run_notifications.py``, which stay in the tree unchanged and unused.
    """

    _human_turns: Optional[dict] = None  # served notice key -> (seen_at, payload, live source or None)
    _restart_initiator: Optional[str] = None
    _restart_targets: Optional[list] = None  # this stop's audience, owed "back online" by the next boot
    _restart_human_turns: Optional[list] = None  # this stop's human-turn memory, for the next boot
    _boot_recorded_initiator: Optional[str] = None  # the CLI's initiator record, consumed at boot
    _planned_restart_notice_lock: Optional[Any] = None  # asyncio.Lock, made on first replay

    # ---- inputs --------------------------------------------------------------------------------
    def _notice_profile(self, name: Optional[str]) -> Optional[str]:
        """Served-profile key for *name*: a secondary's name, else None (the launch profile)."""
        name = (name or "").strip()
        return name if name and name in (getattr(self, "_profile_configs", None) or {}) else None

    def _payload_key(self, payload: dict) -> tuple:
        from gateway.run_notifications import _served_notice_target_key
        return _served_notice_target_key(self._notice_profile(payload.get("profile")), str(payload.get("platform")),
                                         payload.get("chat_id"), payload.get("thread_id"))

    @staticmethod
    def _payload_chat(payload: dict) -> tuple:
        from gateway.run_shutdown import _delivery_target_key
        return _delivery_target_key(str(payload.get("platform")), payload.get("chat_id"), payload.get("thread_id"),
                                    profile=payload.get("profile"))

    def _note_human_turn(self, source: Any, *, seen_at: Optional[float] = None, payload: Optional[dict] = None) -> None:
        """Remember that a person spoke in *source*'s chat (or re-seed a persisted *payload*)."""
        if payload is None:
            if not is_human_turn(source):
                return
            payload = target_payload(source)
        now = time.time()
        seen_at = now if seen_at is None else seen_at
        turns = self._human_turns if self._human_turns is not None else {}
        self._human_turns = turns
        key = self._payload_key(payload)
        turns.pop(key, None)
        turns[key] = (seen_at, payload, source)
        for stale in [k for k, (at, _p, _s) in turns.items() if now - at > HUMAN_TURN_WINDOW_SECONDS]:
            del turns[stale]

    def _admit_inbound_turn(self, event: Any) -> bool:
        """Bot-loop budget and chain rules for one authorized inbound message; an admitted message a
        person wrote is also a human turn. ``inherit_channel_pin`` marks a prompt the gateway wrote
        itself (goal continuation, heartbeat, loop tick), a restart-recovered one included."""
        if not (self._admit_bot_message_for_source(event.source) and self._admit_bot_chain(event)):
            return False
        if not (getattr(event, "internal", False) or getattr(event, "inherit_channel_pin", False)):
            self._note_human_turn(event.source)
        return True

    def _is_served_profile(self, name: Optional[str]) -> bool:
        name = (name or "").strip()
        return (not name or name in ("default", getattr(self, "_primary_profile_name", "default"))
                or self._notice_profile(name) is not None or name in (getattr(self, "_profile_adapters", None) or {}))

    def _active_human_targets(self) -> list[tuple[dict, Any]]:
        """``(payload with human_turn_at, live source or None)`` per chat with a recent human turn on a
        profile this process still serves (a parked profile's chat has no bot to hear from)."""
        now = time.time()
        return [({**payload, "human_turn_at": at}, source)
                for at, payload, source in (self._human_turns or {}).values()
                if now - at <= HUMAN_TURN_WINDOW_SECONDS and self._is_served_profile(payload.get("profile"))]

    def _initiator_home_payload(self) -> Optional[dict]:
        """The initiating profile's Telegram home (launch profile when unknown), if it has one and allows it."""
        profile = self._notice_profile(self._restart_initiator)
        for served, platform, cfg in self._served_home_channel_configs():
            home = cfg.home_channel
            if served == profile and platform is Platform.TELEGRAM and home and home.chat_id:
                if self._notice_allowed(platform, "initiator home channel", cfg):
                    return _home_payload(profile, platform, home)
                return None
        logger.info("Restart notice: initiating profile %s has no Telegram home channel", profile or "(launch)")
        return None

    def _resolve_restart_initiator(self, restart_source: Any) -> Optional[str]:
        if restart_source is not None:
            return getattr(restart_source, "profile", None) or "default"
        from gateway.run import _hermes_home
        return read_restart_initiator(_hermes_home)

    def _restart_marker_fields(self) -> dict:
        """What the planned-restart marker carries for the next boot (``write_planned_restart_marker``).
        No ``targets`` when the shutdown pass never ran: the boot then falls back to the initiator's home.
        A chat ``/restart`` writes the marker too: its requester is answered by ``.restart_notify.json``,
        the rest of the audience from here."""
        fields = {"initiator": self._restart_initiator}
        if self._restart_targets is not None:
            fields["targets"] = list(self._restart_targets)
            fields["human_turns"] = list(self._restart_human_turns or [])
        return fields

    def _take_boot_restart_initiator(self) -> None:
        """Consume the CLI's initiator record once per boot: it named the stop that just ended (the
        stopping gateway already copied it into the marker), so it must not outlive this boot and
        misattribute a later stop."""
        from gateway.run import _hermes_home
        self._boot_recorded_initiator = read_restart_initiator(_hermes_home, consume=True)

    # ---- shutdown ------------------------------------------------------------------------------
    async def _notify_active_sessions_of_shutdown(self) -> None:
        """Send the restart/shutdown notice to this stop's audience (module docstring).

        Called at the start of stop() while adapters are connected; send failures never block shutdown.
        A chat ``/restart``'s own chat is left out: its ack already answered, and ``.restart_notify.json``
        owes it the "restarted" reply.
        """
        from gateway.run_shutdown_home_notice import HOME_NOTICE_MUTED, HOME_NOTICE_SENT
        restart_source = self._restart_command_source if self._restart_requested else None
        msg = t("gateway.shutdown.notice_restart" if self._restart_requested else "gateway.shutdown.notice_shutdown")
        self._restart_initiator = self._resolve_restart_initiator(restart_source)
        active = list(self._active_human_targets())
        # The next boot's human-turn memory, the /restart chat included (it is answered elsewhere).
        self._restart_human_turns = [payload for payload, _source in active]
        told: list[dict] = []
        self._restart_targets = told
        skip_reason = self._home_shutdown_broadcast_skip_reason()
        # A takeover is no outage and a restart loop must go quiet: nobody is told, so nobody is owed.
        if self._planned_takeover_shutdown or self._home_shutdown_notice == HOME_NOTICE_MUTED:
            logger.info("Shutdown notices suppressed: %s", skip_reason)
            return
        excluded = set()
        if restart_source is not None:
            excluded.add(self._payload_chat(target_payload(restart_source)))
        chats = set()

        async def _tell(payload: dict, source: Any) -> None:
            chat = self._payload_chat(payload)
            if chat in excluded or chat in chats:
                return
            chats.add(chat)
            # Only a chat told "going down" is owed "back online": an opted-out, unreachable or
            # suppressed chat would otherwise keep the next boot's marker alive.
            if await self._send_audience_shutdown_notice(payload, source, msg):
                told.append(payload)

        for payload, source in active:
            await _tell(payload, source)
        if skip_reason is not None:
            logger.info("Initiator home-channel shutdown notice suppressed: %s", skip_reason)
        elif self._restart_initiator is not None or not told:
            # An unknown initiator (supervisor, host stop) has no Telegram of its own: the launch
            # profile's home hears only when no active chat was told, so nobody is pinged twice.
            home = self._initiator_home_payload()
            if home is not None:
                await _tell(home, None)
        if told:
            self._home_shutdown_notice = HOME_NOTICE_SENT
        logger.info("Shutdown notice audience: %d chat(s), %d delivered", len(chats), len(told))

    async def _send_audience_shutdown_notice(self, payload: dict, source: Any, msg: str) -> bool:
        """One shutdown notice through the chat's own profile bot; True when delivered."""
        from gateway.run import _async_profile_runtime_scope
        from gateway.warning_notifications import present_notification
        platform_str, chat_id, thread_id = payload["platform"], payload["chat_id"], payload.get("thread_id")
        profile = payload.get("profile")
        try:
            platform = Platform(platform_str)
            # The chat's OWN profile's bot, never a bare self.adapters hit: under multiplex that is the
            # default bot, so a secondary's notice would land in the user's chat from the wrong bot.
            adapter = self._delivery_adapter_for(source) if source is not None else None
            adapter = adapter or self._authorization_adapter(platform, profile)
            # A home payload already passed its own profile's opt-out; ``self.config`` is the launch profile's.
            if adapter is None or (not payload.get("home") and not self._notice_allowed(platform, "active session")):
                return False
            metadata = self._thread_metadata_for_target(
                platform, chat_id, thread_id, chat_type=payload.get("chat_type"),
                reply_to_message_id=getattr(source, "message_id", None), adapter=adapter)
        except Exception as e:  # health: allow BLE001 -- one bad target never blocks the rest of shutdown
            logger.debug("Failed to send shutdown notification to %s:%s: %s", platform_str, chat_id, e)
            return False
        sent: list[bool] = []

        async def _send() -> None:
            kind = "home channel" if payload.get("home") else "active chat"
            sent.append(await self._send_shutdown_notice(adapter, chat_id, msg, kind, platform_str, metadata=metadata))

        # present_notification reads the ACTIVE profile's display settings: bind the chat's own profile.
        profile_home = (getattr(self, "_served_profile_homes", None) or {}).get(self._notice_profile(profile))
        async with _async_profile_runtime_scope(profile_home) if profile_home else nullcontext():
            await present_notification(_send, platform=platform)
        if sent and sent[0]:
            logger.info("Shutdown notice delivered: profile=%s %s:%s", profile or "default", platform_str, chat_id)
            return True
        return False

    # ---- next boot -----------------------------------------------------------------------------
    def _boot_restart_targets(self, data: dict) -> list:
        """The audience the stopping process recorded, else (it predates this, crashed, or never ran the
        shutdown pass) the recorded initiator's Telegram home. Re-seeds the human-turn memory either way;
        a target whose profile this process no longer serves has no bot to reach it and is not owed."""
        for payload in data.get("human_turns") or []:
            if isinstance(payload, dict) and isinstance(payload.get("human_turn_at"), (int, float)):
                clean = {k: v for k, v in payload.items() if k != "human_turn_at"}
                self._note_human_turn(None, seen_at=payload["human_turn_at"], payload=clean)
        targets = data.get("targets")
        if isinstance(targets, list):
            return [p for p in targets if isinstance(p, dict) and p.get("platform") and p.get("chat_id")
                    and self._is_served_profile(p.get("profile"))]
        self._restart_initiator = data.get("initiator") or self._boot_recorded_initiator
        home = self._initiator_home_payload()
        return [home] if home is not None else []

    async def _replay_pending_planned_restart_notification(self) -> None:
        """Send "back online" to every target of ``.restart_pending.json`` still owed one; clear the
        marker only once all of them were reached.

        Runs from the boot pass and again from ``_install_reconnected_adapter``, so a chat whose platform
        was down at boot gets its notice when the platform comes back (#112109). Delivered targets are
        recorded in the marker so neither a later replay nor the next process notifies a chat twice. The
        lock serializes a boot pass that outlived the restore gate against a concurrent reconnect replay.
        """
        import asyncio

        from gateway.run import _planned_restart_notification_path
        from gateway.run_notifications_restart import _RESTART_NOTICE_TTL_SECONDS

        self._note_restart_notice_boot()
        if self._planned_restart_notice_lock is None:
            self._planned_restart_notice_lock = asyncio.Lock()
        async with self._planned_restart_notice_lock:
            path = _planned_restart_notification_path()
            if not path.exists():
                return
            try:
                data = json.loads(path.read_text(encoding="utf-8-sig"))
                if "boot_targets" not in data:
                    data["boot_targets"] = self._boot_restart_targets(data)
                    data["boot_at"] = time.time()
                elif time.time() - data.get("boot_at", 0) > _RESTART_NOTICE_TTL_SECONDS:
                    logger.warning("Back-online notice dropped: still undelivered after %d minutes",
                                   _RESTART_NOTICE_TTL_SECONDS // 60)
                    path.unlink(missing_ok=True)
                    return
                delivered = {tuple(target) for target in data.get("delivered_targets", [])}
                owed = {self._payload_key(payload): payload for payload in data["boot_targets"]}
                chats = {self._payload_chat(owed[key]) for key in delivered if key in owed}
                for key, payload in owed.items():
                    if key in delivered:
                        continue
                    if self._payload_chat(payload) in chats:  # one chat shared by two profiles: one notice
                        delivered.add(key)
                        continue
                    try:
                        reached, keep = await self._deliver_restart_notification(
                            payload, message=t("gateway.startup.online"))
                    except Exception:  # health: allow BLE001 -- one broken target never starves the rest
                        logger.warning("Back-online notice to %s:%s failed", payload["platform"], payload["chat_id"],
                                       exc_info=True)
                        continue
                    if reached is not None:
                        chats.add(self._payload_chat(payload))
                        logger.info("Back-online notice delivered: profile=%s %s:%s",
                                    payload.get("profile") or "default", payload["platform"], payload["chat_id"])
                    if reached is not None or not keep:  # reached, opted out or permanently refused
                        delivered.add(key)
                if set(owed) <= delivered:
                    path.unlink(missing_ok=True)
                    return
                data["delivered_targets"] = [list(target) for target in delivered]
                atomic_json_write(path, data, indent=None)
            except Exception:
                logger.warning("Planned-restart notification remains pending", exc_info=True)
