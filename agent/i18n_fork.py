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
        "gateway.voice.disabled_text":
            "Voice mode disabled. Text-only replies. Spoken summaries are off too.",
        "gateway.skills.human_only":
            "Only a human can approve a staged skill write.",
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
        "gateway.voice.disabled_text":
            "语音模式已禁用。仅文本回复。语音摘要也已关闭。",
        "gateway.skills.human_only":
            "只有真人可以批准暂存的技能写入。",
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
        "gateway.voice.disabled_text":
            "語音模式已停用。僅文字回覆。語音摘要也已關閉。",
        "gateway.skills.human_only":
            "只有真人可以批准暫存的技能寫入。",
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
        "gateway.voice.disabled_text":
            "音声モードを無効にしました。テキストのみで返信します。音声要約もオフにしました。",
        "gateway.skills.human_only":
            "ステージされたスキル書き込みを承認できるのは人間だけです。",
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
        "gateway.voice.disabled_text":
            "Sprachmodus deaktiviert. Nur Textantworten. Gesprochene Zusammenfassungen sind ebenfalls aus.",
        "gateway.skills.human_only":
            "Nur ein Mensch kann einen vorgemerkten Skill-Schreibvorgang genehmigen.",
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
        "gateway.voice.disabled_text":
            "Modo de voz desactivado. Respuestas solo de texto. Los resúmenes hablados también están desactivados.",
        "gateway.skills.human_only":
            "Solo una persona puede aprobar una escritura de skill pendiente.",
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
        "gateway.voice.disabled_text":
            "Mode vocal désactivé. Réponses uniquement textuelles. Les résumés vocaux sont aussi désactivés.",
        "gateway.skills.human_only":
            "Seul un humain peut approuver une écriture de skill en attente.",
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
        "gateway.voice.disabled_text":
            "Sesli mod devre dışı. Yalnızca metin yanıtları. Sesli özetler de kapatıldı.",
        "gateway.skills.human_only":
            "Hazırlanan bir skill yazımını yalnızca bir insan onaylayabilir.",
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
        "gateway.voice.disabled_text":
            "Голосовий режим вимкнено. Лише текстові відповіді. Голосові підсумки теж вимкнено.",
        "gateway.skills.human_only":
            "Схвалити підготовлений запис навички може лише людина.",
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
        "gateway.voice.disabled_text":
            "Stemmodus gedeaktiveer. Slegs teks-antwoorde. Gesproke opsommings is ook af.",
        "gateway.skills.human_only":
            "Slegs 'n mens kan 'n voorbereide vaardigheid-skrywe goedkeur.",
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
        "gateway.voice.disabled_text":
            "음성 모드가 비활성화되었습니다. 텍스트로만 응답합니다. 음성 요약도 꺼졌습니다.",
        "gateway.skills.human_only":
            "대기 중인 스킬 쓰기는 사람만 승인할 수 있어요.",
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
        "gateway.voice.disabled_text":
            "Modalità vocale disattivata. Risposte solo testuali. Anche i riepiloghi vocali sono disattivati.",
        "gateway.skills.human_only":
            "Solo una persona può approvare una scrittura di skill in attesa.",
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
        "gateway.voice.disabled_text":
            "Mód gutha díchumasaithe. Freagraí téacs amháin. Tá achoimrí labhartha múchta freisin.",
        "gateway.skills.human_only":
            "Ní féidir ach le duine scríobh scile stáitsithe a cheadú.",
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
        "gateway.voice.disabled_text":
            "Modo de voz desativado. Respostas apenas em texto. Os resumos falados também estão desativados.",
        "gateway.skills.human_only":
            "Só uma pessoa pode aprovar uma gravação de skill pendente.",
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
        "gateway.voice.disabled_text":
            "Голосовой режим отключён. Только текстовые ответы. Голосовые сводки тоже отключены.",
        "gateway.skills.human_only":
            "Одобрить отложенную запись навыка может только человек.",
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
        "gateway.voice.disabled_text":
            "Hangmód kikapcsolva. Csak szöveges válaszok. A hangos összefoglalók is ki vannak kapcsolva.",
        "gateway.skills.human_only":
            "Várakozó skillírást csak ember hagyhat jóvá.",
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
        "gateway.voice.disabled_text":
            "وضع الصوت مُعطّل. ردود نصّية فقط. الملخصات الصوتية متوقفة أيضًا.",
        "gateway.skills.human_only":
            "لا يوافق على كتابة مهارة مُجهَّزة إلا إنسان.",
        "platform.discord.command.new.arg_prompt":
            "رسالة أولى اختيارية للمحادثة الجديدة",
    },
}
