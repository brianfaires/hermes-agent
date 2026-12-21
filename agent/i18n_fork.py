"""Strings only this fork uses, per language, merged over ``locales/<lang>.yaml`` by ``agent.i18n``.

Kept out of ``locales/``, which upstream edits constantly. ``gateway.voice.disabled_text`` replaces
upstream's text; the other keys are new. Every language carries every key.
"""

from __future__ import annotations

FORK_STRINGS: dict[str, dict[str, str]] = {
    "en": {
        "gateway.kanban.wake.scheduled":
            "parked (scheduled); check its stated trigger",
        "gateway.kanban.ping.scheduled":
            "⏸ {head} parked{reason}",
        "gateway.reset.thread_opened":
            "🧵 New session started in {thread}",
        "platform.discord.command.new.arg_prompt":
            "Optional first message for the new conversation",
    },
    "zh": {
        "gateway.kanban.wake.scheduled":
            "parked (scheduled); check its stated trigger",
        "gateway.kanban.ping.scheduled":
            "⏸ {head} parked{reason}",
        "gateway.reset.thread_opened":
            "🧵 已在 {thread} 中开始新会话",
        "platform.discord.command.new.arg_prompt":
            "新对话的第一条消息（可选）",
    },
    "zh-hant": {
        "gateway.kanban.wake.scheduled":
            "parked (scheduled); check its stated trigger",
        "gateway.kanban.ping.scheduled":
            "⏸ {head} parked{reason}",
        "gateway.reset.thread_opened":
            "🧵 已在 {thread} 中開始新工作階段",
        "platform.discord.command.new.arg_prompt":
            "新對話的第一則訊息（選填）",
    },
    "ja": {
        "gateway.kanban.wake.scheduled":
            "parked (scheduled); check its stated trigger",
        "gateway.kanban.ping.scheduled":
            "⏸ {head} parked{reason}",
        "gateway.reset.thread_opened":
            "🧵 {thread} で新しいセッションを開始しました",
        "platform.discord.command.new.arg_prompt":
            "新しい会話の最初のメッセージ（任意）",
    },
    "de": {
        "gateway.kanban.wake.scheduled":
            "parked (scheduled); check its stated trigger",
        "gateway.kanban.ping.scheduled":
            "⏸ {head} parked{reason}",
        "gateway.reset.thread_opened":
            "🧵 Neue Sitzung in {thread} gestartet",
        "platform.discord.command.new.arg_prompt":
            "Optionale erste Nachricht für die neue Konversation",
    },
    "es": {
        "gateway.kanban.wake.scheduled":
            "parked (scheduled); check its stated trigger",
        "gateway.kanban.ping.scheduled":
            "⏸ {head} parked{reason}",
        "gateway.reset.thread_opened":
            "🧵 Nueva sesión iniciada en {thread}",
        "platform.discord.command.new.arg_prompt":
            "Primer mensaje opcional para la conversación nueva",
    },
    "fr": {
        "gateway.kanban.wake.scheduled":
            "parked (scheduled); check its stated trigger",
        "gateway.kanban.ping.scheduled":
            "⏸ {head} parked{reason}",
        "gateway.reset.thread_opened":
            "🧵 Nouvelle session démarrée dans {thread}",
        "platform.discord.command.new.arg_prompt":
            "Premier message facultatif pour la nouvelle conversation",
    },
    "tr": {
        "gateway.kanban.wake.scheduled":
            "parked (scheduled); check its stated trigger",
        "gateway.kanban.ping.scheduled":
            "⏸ {head} parked{reason}",
        "gateway.reset.thread_opened":
            "🧵 Yeni oturum {thread} içinde başlatıldı",
        "platform.discord.command.new.arg_prompt":
            "Yeni konuşma için isteğe bağlı ilk mesaj",
    },
    "uk": {
        "gateway.kanban.wake.scheduled":
            "parked (scheduled); check its stated trigger",
        "gateway.kanban.ping.scheduled":
            "⏸ {head} parked{reason}",
        "gateway.reset.thread_opened":
            "🧵 Нову сесію розпочато в {thread}",
        "platform.discord.command.new.arg_prompt":
            "Необов'язкове перше повідомлення для нової розмови",
    },
    "af": {
        "gateway.kanban.wake.scheduled":
            "parked (scheduled); check its stated trigger",
        "gateway.kanban.ping.scheduled":
            "⏸ {head} parked{reason}",
        "gateway.reset.thread_opened":
            "🧵 Nuwe sessie begin in {thread}",
        "platform.discord.command.new.arg_prompt":
            "Opsionele eerste boodskap vir die nuwe gesprek",
    },
    "ko": {
        "gateway.kanban.wake.scheduled":
            "parked (scheduled); check its stated trigger",
        "gateway.kanban.ping.scheduled":
            "⏸ {head} parked{reason}",
        "gateway.reset.thread_opened":
            "🧵 {thread}에서 새 세션을 시작했습니다",
        "platform.discord.command.new.arg_prompt":
            "새 대화의 첫 메시지(선택 사항)",
    },
    "it": {
        "gateway.kanban.wake.scheduled":
            "parked (scheduled); check its stated trigger",
        "gateway.kanban.ping.scheduled":
            "⏸ {head} parked{reason}",
        "gateway.reset.thread_opened":
            "🧵 Nuova sessione avviata in {thread}",
        "platform.discord.command.new.arg_prompt":
            "Primo messaggio facoltativo per la nuova conversazione",
    },
    "ga": {
        "gateway.kanban.wake.scheduled":
            "parked (scheduled); check its stated trigger",
        "gateway.kanban.ping.scheduled":
            "⏸ {head} parked{reason}",
        "gateway.reset.thread_opened":
            "🧵 Seisiún nua tosaithe in {thread}",
        "platform.discord.command.new.arg_prompt":
            "Céad teachtaireacht roghnach don chomhrá nua",
    },
    "pt": {
        "gateway.kanban.wake.scheduled":
            "parked (scheduled); check its stated trigger",
        "gateway.kanban.ping.scheduled":
            "⏸ {head} parked{reason}",
        "gateway.reset.thread_opened":
            "🧵 Nova sessão iniciada em {thread}",
        "platform.discord.command.new.arg_prompt":
            "Primeira mensagem opcional para a nova conversa",
    },
    "ru": {
        "gateway.kanban.wake.scheduled":
            "parked (scheduled); check its stated trigger",
        "gateway.kanban.ping.scheduled":
            "⏸ {head} parked{reason}",
        "gateway.reset.thread_opened":
            "🧵 Новая сессия начата в {thread}",
        "platform.discord.command.new.arg_prompt":
            "Необязательное первое сообщение для нового разговора",
    },
    "hu": {
        "gateway.kanban.wake.scheduled":
            "parked (scheduled); check its stated trigger",
        "gateway.kanban.ping.scheduled":
            "⏸ {head} parked{reason}",
        "gateway.reset.thread_opened":
            "🧵 Új munkamenet indult itt: {thread}",
        "platform.discord.command.new.arg_prompt":
            "Opcionális első üzenet az új beszélgetéshez",
    },
    "ar": {
        "gateway.kanban.wake.scheduled":
            "parked (scheduled); check its stated trigger",
        "gateway.kanban.ping.scheduled":
            "⏸ {head} parked{reason}",
        "gateway.reset.thread_opened":
            "🧵 بدأت جلسة جديدة في {thread}",
        "platform.discord.command.new.arg_prompt":
            "رسالة أولى اختيارية للمحادثة الجديدة",
    },
}
