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
        "gateway.voice.repeat_none":
            "No earlier reply to repeat.",
        "gateway.voice.approval_ambiguous":
            "{count} approvals are waiting, so a spoken answer is ambiguous. Answer in text: /approve or /deny for the oldest, or add 'all'.",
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
        "gateway.voice.repeat_none":
            "没有可重复的上一条回复。",
        "gateway.voice.approval_ambiguous":
            "有 {count} 个批准正在等待，语音回答无法确定对象。请用文字回答：/approve 或 /deny 处理最早的一个，或加上 'all'。",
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
        "gateway.voice.repeat_none":
            "沒有可重複的上一則回覆。",
        "gateway.voice.approval_ambiguous":
            "有 {count} 個核准正在等待，語音回答無法判斷對象。請用文字回答：/approve 或 /deny 處理最早的一個，或加上 'all'。",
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
        "gateway.voice.repeat_none":
            "繰り返す前の返信はありません。",
        "gateway.voice.approval_ambiguous":
            "承認待ちが {count} 件あるため、音声での回答は曖昧です。テキストで回答してください: 最も古いものには /approve または /deny、すべてには 'all' を付けてください。",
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
        "gateway.voice.repeat_none":
            "Keine frühere Antwort zum Wiederholen.",
        "gateway.voice.approval_ambiguous":
            "{count} Freigaben warten, eine gesprochene Antwort ist daher mehrdeutig. Antworte per Text: /approve oder /deny für die älteste, oder hänge 'all' an.",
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
        "gateway.voice.repeat_none":
            "No hay una respuesta anterior que repetir.",
        "gateway.voice.approval_ambiguous":
            "Hay {count} aprobaciones en espera, así que una respuesta hablada es ambigua. Responde por texto: /approve o /deny para la más antigua, o añade 'all'.",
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
        "gateway.voice.repeat_none":
            "Aucune réponse précédente à répéter.",
        "gateway.voice.approval_ambiguous":
            "{count} approbations sont en attente : une réponse orale est ambiguë. Répondez par écrit : /approve ou /deny pour la plus ancienne, ou ajoutez 'all'.",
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
        "gateway.voice.repeat_none":
            "Tekrarlanacak önceki bir yanıt yok.",
        "gateway.voice.approval_ambiguous":
            "{count} onay bekliyor, bu yüzden sesli yanıt belirsiz. Metinle yanıtlayın: en eskisi için /approve veya /deny, ya da 'all' ekleyin.",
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
        "gateway.voice.repeat_none":
            "Немає попередньої відповіді для повтору.",
        "gateway.voice.approval_ambiguous":
            "Очікують {count} підтверджень, тож голосова відповідь неоднозначна. Відповідайте текстом: /approve або /deny для найстарішого, або додайте 'all'.",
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
        "gateway.voice.repeat_none":
            "Geen vorige antwoord om te herhaal nie.",
        "gateway.voice.approval_ambiguous":
            "{count} goedkeurings wag, so 'n gesproke antwoord is dubbelsinnig. Antwoord in teks: /approve of /deny vir die oudste, of voeg 'all' by.",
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
        "gateway.voice.repeat_none":
            "반복할 이전 답변이 없어요.",
        "gateway.voice.approval_ambiguous":
            "승인 대기 중인 항목이 {count}개라 음성 답변은 모호해요. 텍스트로 답해 주세요: 가장 오래된 항목은 /approve 또는 /deny, 전체는 'all'을 붙이세요.",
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
        "gateway.voice.repeat_none":
            "Nessuna risposta precedente da ripetere.",
        "gateway.voice.approval_ambiguous":
            "Ci sono {count} approvazioni in attesa, quindi una risposta vocale è ambigua. Rispondi per testo: /approve o /deny per la più vecchia, oppure aggiungi 'all'.",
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
        "gateway.voice.repeat_none":
            "Níl aon fhreagra roimhe seo le hathrá.",
        "gateway.voice.approval_ambiguous":
            "Tá {count} faomhadh ag fanacht, mar sin tá freagra labhartha débhríoch. Freagair i dtéacs: /approve nó /deny don cheann is sine, nó cuir 'all' leis.",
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
        "gateway.voice.repeat_none":
            "Não há resposta anterior para repetir.",
        "gateway.voice.approval_ambiguous":
            "Há {count} aprovações pendentes, então uma resposta falada é ambígua. Responda por texto: /approve ou /deny para a mais antiga, ou adicione 'all'.",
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
        "gateway.voice.repeat_none":
            "Нет предыдущего ответа для повтора.",
        "gateway.voice.approval_ambiguous":
            "Ожидают {count} подтверждений, поэтому голосовой ответ неоднозначен. Ответьте текстом: /approve или /deny для самого старого или добавьте 'all'.",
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
        "gateway.voice.repeat_none":
            "Nincs korábbi válasz, amit megismételhetnék.",
        "gateway.voice.approval_ambiguous":
            "{count} jóváhagyás vár, ezért a szóbeli válasz nem egyértelmű. Válaszolj szövegben: /approve vagy /deny a legrégebbire, vagy írd hozzá: 'all'.",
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
        "gateway.voice.repeat_none":
            "لا يوجد رد سابق لتكراره.",
        "gateway.voice.approval_ambiguous":
            "هناك {count} موافقات في الانتظار، لذا فإن الرد الصوتي غامض. أجب نصيًا: ‎/approve أو ‎/deny للأقدم، أو أضف 'all'.",
        "gateway.skills.human_only":
            "لا يوافق على كتابة مهارة مُجهَّزة إلا إنسان.",
        "platform.discord.command.new.arg_prompt":
            "رسالة أولى اختيارية للمحادثة الجديدة",
    },
}
