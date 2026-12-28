"""Strings only this fork uses, per language, merged over ``locales/<lang>.yaml`` by ``agent.i18n``.

Kept out of ``locales/``, which upstream edits constantly. Every key is new and every
language carries every key.
"""

from __future__ import annotations

FORK_STRINGS: dict[str, dict[str, str]] = {
    "en": {
        "gateway.kanban.wake.scheduled":
            "parked (scheduled); check its stated trigger",
        "gateway.kanban.ping.scheduled":
            "⏸ {head} parked{reason}",
        "gateway.voice.memo_enabled":
            "Memo mode enabled.\nEach reply comes as text, followed by a short spoken summary.",
        "gateway.voice.label_memo":
            "Memo (short spoken summary after each reply)",
        "gateway.voice.help_memo":
            "\n• `/voice memo` — text reply plus a short spoken summary",
        "platform.discord.command.voice.choice_memo":
            "memo — short spoken summary",
        "gateway.voice.repeat_none":
            "No earlier reply to repeat.",
        "gateway.voice.approval_ambiguous":
            "{count} approvals are waiting, so a spoken answer is ambiguous. Answer in text: /approve or /deny for the oldest, or add 'all'.",
        "gateway.voice.speakers_on":
            "Speaker mode on for this call: I stop listening while I talk, so I can't hear myself. You can't interrupt me until /voice speakers off.",
        "gateway.voice.speakers_off":
            "Speaker mode off: you can talk over me to interrupt. Use headphones, or I may hear myself.",
        "gateway.voice.speakers_usage":
            "Usage: /voice speakers on|off",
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
        "gateway.voice.memo_enabled":
            "已启用备忘模式。\n每条回复先发送文本，再附上简短的语音摘要。",
        "gateway.voice.label_memo":
            "备忘（每条回复后附简短语音摘要）",
        "gateway.voice.help_memo":
            "\n• `/voice memo` — 文本回复加简短语音摘要",
        "platform.discord.command.voice.choice_memo":
            "memo — 简短语音摘要",
        "gateway.voice.repeat_none":
            "没有可重复的上一条回复。",
        "gateway.voice.approval_ambiguous":
            "有 {count} 个批准正在等待，语音回答无法确定对象。请用文字回答：/approve 或 /deny 处理最早的一个，或加上 'all'。",
        "gateway.voice.speakers_on":
            "本次通话已开启扬声器模式：我说话时停止收听，以免听到自己。在 /voice speakers off 之前你无法打断我。",
        "gateway.voice.speakers_off":
            "扬声器模式已关闭：你可以直接说话打断我。请使用耳机，否则我可能会听到自己。",
        "gateway.voice.speakers_usage":
            "用法：/voice speakers on|off",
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
        "gateway.voice.memo_enabled":
            "已啟用備忘模式。\n每則回覆先傳送文字，再附上簡短的語音摘要。",
        "gateway.voice.label_memo":
            "備忘（每則回覆後附簡短語音摘要）",
        "gateway.voice.help_memo":
            "\n• `/voice memo` — 文字回覆加簡短語音摘要",
        "platform.discord.command.voice.choice_memo":
            "memo — 簡短語音摘要",
        "gateway.voice.repeat_none":
            "沒有可重複的上一則回覆。",
        "gateway.voice.approval_ambiguous":
            "有 {count} 個核准正在等待，語音回答無法判斷對象。請用文字回答：/approve 或 /deny 處理最早的一個，或加上 'all'。",
        "gateway.voice.speakers_on":
            "本次通話已開啟喇叭模式：我說話時停止收聽，以免聽到自己。在 /voice speakers off 之前你無法打斷我。",
        "gateway.voice.speakers_off":
            "喇叭模式已關閉：你可以直接說話打斷我。請使用耳機，否則我可能會聽到自己。",
        "gateway.voice.speakers_usage":
            "用法：/voice speakers on|off",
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
        "gateway.voice.memo_enabled":
            "メモモードを有効にしました。\n返信はテキストで届き、その後に短い音声要約が続きます。",
        "gateway.voice.label_memo":
            "メモ（返信ごとに短い音声要約）",
        "gateway.voice.help_memo":
            "\n• `/voice memo` — テキスト返信と短い音声要約",
        "platform.discord.command.voice.choice_memo":
            "memo — 短い音声要約",
        "gateway.voice.repeat_none":
            "繰り返す前の返信はありません。",
        "gateway.voice.approval_ambiguous":
            "承認待ちが {count} 件あるため、音声での回答は曖昧です。テキストで回答してください: 最も古いものには /approve または /deny、すべてには 'all' を付けてください。",
        "gateway.voice.speakers_on":
            "この通話でスピーカーモードをオンにしました。自分の声を拾わないよう、話している間は聞き取りを止めます。/voice speakers off まで割り込みはできません。",
        "gateway.voice.speakers_off":
            "スピーカーモードをオフにしました。話しかければ割り込めます。ヘッドホンを使ってください。使わないと自分の声を拾うことがあります。",
        "gateway.voice.speakers_usage":
            "使い方: /voice speakers on|off",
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
        "gateway.voice.memo_enabled":
            "Memo-Modus aktiviert.\nJede Antwort kommt als Text, gefolgt von einer kurzen gesprochenen Zusammenfassung.",
        "gateway.voice.label_memo":
            "Memo (kurze gesprochene Zusammenfassung nach jeder Antwort)",
        "gateway.voice.help_memo":
            "\n• `/voice memo` — Textantwort plus kurze gesprochene Zusammenfassung",
        "platform.discord.command.voice.choice_memo":
            "memo — kurze gesprochene Zusammenfassung",
        "gateway.voice.repeat_none":
            "Keine frühere Antwort zum Wiederholen.",
        "gateway.voice.approval_ambiguous":
            "{count} Freigaben warten, eine gesprochene Antwort ist daher mehrdeutig. Antworte per Text: /approve oder /deny für die älteste, oder hänge 'all' an.",
        "gateway.voice.speakers_on":
            "Lautsprechermodus für diesen Anruf an: Während ich spreche, höre ich nicht zu, damit ich mich nicht selbst höre. Unterbrechen geht erst wieder nach /voice speakers off.",
        "gateway.voice.speakers_off":
            "Lautsprechermodus aus: Du kannst mich unterbrechen, indem du einfach sprichst. Nutze Kopfhörer, sonst höre ich mich womöglich selbst.",
        "gateway.voice.speakers_usage":
            "Verwendung: /voice speakers on|off",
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
        "gateway.voice.memo_enabled":
            "Modo memo activado.\nCada respuesta llega como texto, seguida de un breve resumen hablado.",
        "gateway.voice.label_memo":
            "Memo (breve resumen hablado tras cada respuesta)",
        "gateway.voice.help_memo":
            "\n• `/voice memo` — respuesta de texto y un breve resumen hablado",
        "platform.discord.command.voice.choice_memo":
            "memo — breve resumen hablado",
        "gateway.voice.repeat_none":
            "No hay una respuesta anterior que repetir.",
        "gateway.voice.approval_ambiguous":
            "Hay {count} aprobaciones en espera, así que una respuesta hablada es ambigua. Responde por texto: /approve o /deny para la más antigua, o añade 'all'.",
        "gateway.voice.speakers_on":
            "Modo altavoz activado en esta llamada: dejo de escuchar mientras hablo para no oírme a mí mismo. No podrás interrumpirme hasta /voice speakers off.",
        "gateway.voice.speakers_off":
            "Modo altavoz desactivado: puedes hablar para interrumpirme. Usa auriculares o podría oírme a mí mismo.",
        "gateway.voice.speakers_usage":
            "Uso: /voice speakers on|off",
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
        "gateway.voice.memo_enabled":
            "Mode mémo activé.\nChaque réponse arrive en texte, suivie d'un court résumé parlé.",
        "gateway.voice.label_memo":
            "Mémo (court résumé parlé après chaque réponse)",
        "gateway.voice.help_memo":
            "\n• `/voice memo` — réponse texte et court résumé parlé",
        "platform.discord.command.voice.choice_memo":
            "memo — court résumé parlé",
        "gateway.voice.repeat_none":
            "Aucune réponse précédente à répéter.",
        "gateway.voice.approval_ambiguous":
            "{count} approbations sont en attente : une réponse orale est ambiguë. Répondez par écrit : /approve ou /deny pour la plus ancienne, ou ajoutez 'all'.",
        "gateway.voice.speakers_on":
            "Mode haut-parleur activé pour cet appel : je n'écoute plus pendant que je parle, pour ne pas m'entendre moi-même. Impossible de m'interrompre avant /voice speakers off.",
        "gateway.voice.speakers_off":
            "Mode haut-parleur désactivé : vous pouvez parler pour m'interrompre. Utilisez un casque, sinon je risque de m'entendre.",
        "gateway.voice.speakers_usage":
            "Utilisation : /voice speakers on|off",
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
        "gateway.voice.memo_enabled":
            "Memo modu etkin.\nHer yanıt metin olarak gelir, ardından kısa bir sesli özet gelir.",
        "gateway.voice.label_memo":
            "Memo (her yanıttan sonra kısa sesli özet)",
        "gateway.voice.help_memo":
            "\n• `/voice memo` — metin yanıtı ve kısa sesli özet",
        "platform.discord.command.voice.choice_memo":
            "memo — kısa sesli özet",
        "gateway.voice.repeat_none":
            "Tekrarlanacak önceki bir yanıt yok.",
        "gateway.voice.approval_ambiguous":
            "{count} onay bekliyor, bu yüzden sesli yanıt belirsiz. Metinle yanıtlayın: en eskisi için /approve veya /deny, ya da 'all' ekleyin.",
        "gateway.voice.speakers_on":
            "Bu arama için hoparlör modu açık: Konuşurken dinlemeyi bırakırım, böylece kendimi duymam. /voice speakers off diyene kadar sözümü kesemezsiniz.",
        "gateway.voice.speakers_off":
            "Hoparlör modu kapalı: Konuşarak sözümü kesebilirsiniz. Kulaklık kullanın, yoksa kendimi duyabilirim.",
        "gateway.voice.speakers_usage":
            "Kullanım: /voice speakers on|off",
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
        "gateway.voice.memo_enabled":
            "Режим memo увімкнено.\nКожна відповідь надходить текстом, а за нею — коротке голосове резюме.",
        "gateway.voice.label_memo":
            "Memo (коротке голосове резюме після кожної відповіді)",
        "gateway.voice.help_memo":
            "\n• `/voice memo` — текстова відповідь і коротке голосове резюме",
        "platform.discord.command.voice.choice_memo":
            "memo — коротке голосове резюме",
        "gateway.voice.repeat_none":
            "Немає попередньої відповіді для повтору.",
        "gateway.voice.approval_ambiguous":
            "Очікують {count} підтверджень, тож голосова відповідь неоднозначна. Відповідайте текстом: /approve або /deny для найстарішого, або додайте 'all'.",
        "gateway.voice.speakers_on":
            "Режим динаміків увімкнено для цього дзвінка: поки я говорю, я не слухаю, щоб не чути себе. Перебити мене можна буде лише після /voice speakers off.",
        "gateway.voice.speakers_off":
            "Режим динаміків вимкнено: можна перебити мене, просто заговоривши. Користуйтеся навушниками, інакше я можу почути себе.",
        "gateway.voice.speakers_usage":
            "Використання: /voice speakers on|off",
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
        "gateway.voice.memo_enabled":
            "Memo-modus geaktiveer.\nElke antwoord kom as teks, gevolg deur 'n kort gesproke opsomming.",
        "gateway.voice.label_memo":
            "Memo (kort gesproke opsomming na elke antwoord)",
        "gateway.voice.help_memo":
            "\n• `/voice memo` — teksantwoord plus 'n kort gesproke opsomming",
        "platform.discord.command.voice.choice_memo":
            "memo — kort gesproke opsomming",
        "gateway.voice.repeat_none":
            "Geen vorige antwoord om te herhaal nie.",
        "gateway.voice.approval_ambiguous":
            "{count} goedkeurings wag, so 'n gesproke antwoord is dubbelsinnig. Antwoord in teks: /approve of /deny vir die oudste, of voeg 'all' by.",
        "gateway.voice.speakers_on":
            "Luidsprekermodus aan vir hierdie oproep: ek luister nie terwyl ek praat nie, sodat ek myself nie hoor nie. Jy kan my nie onderbreek tot /voice speakers off nie.",
        "gateway.voice.speakers_off":
            "Luidsprekermodus af: jy kan praat om my te onderbreek. Gebruik oorfone, anders hoor ek dalk myself.",
        "gateway.voice.speakers_usage":
            "Gebruik: /voice speakers on|off",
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
        "gateway.voice.memo_enabled":
            "메모 모드를 켰습니다.\n답변은 텍스트로 오고, 이어서 짧은 음성 요약이 옵니다.",
        "gateway.voice.label_memo":
            "메모 (답변마다 짧은 음성 요약)",
        "gateway.voice.help_memo":
            "\n• `/voice memo` — 텍스트 답변과 짧은 음성 요약",
        "platform.discord.command.voice.choice_memo":
            "memo — 짧은 음성 요약",
        "gateway.voice.repeat_none":
            "반복할 이전 답변이 없어요.",
        "gateway.voice.approval_ambiguous":
            "승인 대기 중인 항목이 {count}개라 음성 답변은 모호해요. 텍스트로 답해 주세요: 가장 오래된 항목은 /approve 또는 /deny, 전체는 'all'을 붙이세요.",
        "gateway.voice.speakers_on":
            "이 통화에서 스피커 모드를 켰어요. 제 목소리를 듣지 않도록 말하는 동안에는 듣지 않아요. /voice speakers off 전까지는 끼어들 수 없어요.",
        "gateway.voice.speakers_off":
            "스피커 모드를 껐어요. 말을 하면 제 말을 끊을 수 있어요. 헤드폰을 쓰세요. 아니면 제 목소리를 들을 수 있어요.",
        "gateway.voice.speakers_usage":
            "사용법: /voice speakers on|off",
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
        "gateway.voice.memo_enabled":
            "Modalità memo attivata.\nOgni risposta arriva come testo, seguita da un breve riassunto parlato.",
        "gateway.voice.label_memo":
            "Memo (breve riassunto parlato dopo ogni risposta)",
        "gateway.voice.help_memo":
            "\n• `/voice memo` — risposta di testo e breve riassunto parlato",
        "platform.discord.command.voice.choice_memo":
            "memo — breve riassunto parlato",
        "gateway.voice.repeat_none":
            "Nessuna risposta precedente da ripetere.",
        "gateway.voice.approval_ambiguous":
            "Ci sono {count} approvazioni in attesa, quindi una risposta vocale è ambigua. Rispondi per testo: /approve o /deny per la più vecchia, oppure aggiungi 'all'.",
        "gateway.voice.speakers_on":
            "Modalità altoparlante attiva per questa chiamata: mentre parlo smetto di ascoltare, così non sento me stesso. Non potrai interrompermi fino a /voice speakers off.",
        "gateway.voice.speakers_off":
            "Modalità altoparlante disattivata: puoi parlare per interrompermi. Usa le cuffie, altrimenti potrei sentire me stesso.",
        "gateway.voice.speakers_usage":
            "Uso: /voice speakers on|off",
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
        "gateway.voice.memo_enabled":
            "Mód memo cumasaithe.\nTagann gach freagra mar théacs, agus achoimre ghearr labhartha ina dhiaidh.",
        "gateway.voice.label_memo":
            "Memo (achoimre ghearr labhartha tar éis gach freagra)",
        "gateway.voice.help_memo":
            "\n• `/voice memo` — freagra téacs agus achoimre ghearr labhartha",
        "platform.discord.command.voice.choice_memo":
            "memo — achoimre ghearr labhartha",
        "gateway.voice.repeat_none":
            "Níl aon fhreagra roimhe seo le hathrá.",
        "gateway.voice.approval_ambiguous":
            "Tá {count} faomhadh ag fanacht, mar sin tá freagra labhartha débhríoch. Freagair i dtéacs: /approve nó /deny don cheann is sine, nó cuir 'all' leis.",
        "gateway.voice.speakers_on":
            "Mód callaire ar siúl don ghlao seo: ní éistim agus mé ag caint, ionas nach gcloisim mé féin. Ní féidir cur isteach orm go dtí /voice speakers off.",
        "gateway.voice.speakers_off":
            "Mód callaire múchta: is féidir leat labhairt chun cur isteach orm. Úsáid cluasáin, nó b'fhéidir go gcloisfinn mé féin.",
        "gateway.voice.speakers_usage":
            "Úsáid: /voice speakers on|off",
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
        "gateway.voice.memo_enabled":
            "Modo memo ativado.\nCada resposta chega como texto, seguida de um breve resumo falado.",
        "gateway.voice.label_memo":
            "Memo (breve resumo falado após cada resposta)",
        "gateway.voice.help_memo":
            "\n• `/voice memo` — resposta em texto e um breve resumo falado",
        "platform.discord.command.voice.choice_memo":
            "memo — breve resumo falado",
        "gateway.voice.repeat_none":
            "Não há resposta anterior para repetir.",
        "gateway.voice.approval_ambiguous":
            "Há {count} aprovações pendentes, então uma resposta falada é ambígua. Responda por texto: /approve ou /deny para a mais antiga, ou adicione 'all'.",
        "gateway.voice.speakers_on":
            "Modo alto-falante ativado nesta chamada: paro de ouvir enquanto falo, para não me ouvir. Você não poderá me interromper até /voice speakers off.",
        "gateway.voice.speakers_off":
            "Modo alto-falante desativado: você pode falar para me interromper. Use fones de ouvido, ou posso me ouvir.",
        "gateway.voice.speakers_usage":
            "Uso: /voice speakers on|off",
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
        "gateway.voice.memo_enabled":
            "Режим memo включён.\nКаждый ответ приходит текстом, а за ним — короткая голосовая сводка.",
        "gateway.voice.label_memo":
            "Memo (короткая голосовая сводка после каждого ответа)",
        "gateway.voice.help_memo":
            "\n• `/voice memo` — текстовый ответ и короткая голосовая сводка",
        "platform.discord.command.voice.choice_memo":
            "memo — короткая голосовая сводка",
        "gateway.voice.repeat_none":
            "Нет предыдущего ответа для повтора.",
        "gateway.voice.approval_ambiguous":
            "Ожидают {count} подтверждений, поэтому голосовой ответ неоднозначен. Ответьте текстом: /approve или /deny для самого старого или добавьте 'all'.",
        "gateway.voice.speakers_on":
            "Режим динамиков включён для этого звонка: пока я говорю, я не слушаю, чтобы не слышать себя. Перебить меня можно будет только после /voice speakers off.",
        "gateway.voice.speakers_off":
            "Режим динамиков выключен: можно перебить меня, просто заговорив. Используйте наушники, иначе я могу услышать себя.",
        "gateway.voice.speakers_usage":
            "Использование: /voice speakers on|off",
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
        "gateway.voice.memo_enabled":
            "Memó mód bekapcsolva.\nMinden válasz szövegként érkezik, utána rövid hangos összefoglalóval.",
        "gateway.voice.label_memo":
            "Memó (rövid hangos összefoglaló minden válasz után)",
        "gateway.voice.help_memo":
            "\n• `/voice memo` — szöveges válasz és rövid hangos összefoglaló",
        "platform.discord.command.voice.choice_memo":
            "memo — rövid hangos összefoglaló",
        "gateway.voice.repeat_none":
            "Nincs korábbi válasz, amit megismételhetnék.",
        "gateway.voice.approval_ambiguous":
            "{count} jóváhagyás vár, ezért a szóbeli válasz nem egyértelmű. Válaszolj szövegben: /approve vagy /deny a legrégebbire, vagy írd hozzá: 'all'.",
        "gateway.voice.speakers_on":
            "Hangszórós mód bekapcsolva ehhez a híváshoz: amíg beszélek, nem figyelek, hogy ne halljam magam. A /voice speakers off parancsig nem tudsz közbeszólni.",
        "gateway.voice.speakers_off":
            "Hangszórós mód kikapcsolva: beszéddel félbeszakíthatsz. Használj fejhallgatót, különben hallhatom magam.",
        "gateway.voice.speakers_usage":
            "Használat: /voice speakers on|off",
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
        "gateway.voice.memo_enabled":
            "تم تفعيل وضع المذكرة.\nيصل كل رد نصًا، يتبعه ملخص صوتي قصير.",
        "gateway.voice.label_memo":
            "مذكرة (ملخص صوتي قصير بعد كل رد)",
        "gateway.voice.help_memo":
            "\n• `/voice memo` — رد نصي مع ملخص صوتي قصير",
        "platform.discord.command.voice.choice_memo":
            "memo — ملخص صوتي قصير",
        "gateway.voice.repeat_none":
            "لا يوجد رد سابق لتكراره.",
        "gateway.voice.approval_ambiguous":
            "هناك {count} موافقات في الانتظار، لذا فإن الرد الصوتي غامض. أجب نصيًا: ‎/approve أو ‎/deny للأقدم، أو أضف 'all'.",
        "gateway.voice.speakers_on":
            "تم تشغيل وضع مكبر الصوت لهذه المكالمة: أتوقف عن الاستماع أثناء حديثي حتى لا أسمع نفسي. لا يمكنك مقاطعتي حتى ‎/voice speakers off.",
        "gateway.voice.speakers_off":
            "تم إيقاف وضع مكبر الصوت: يمكنك التحدث لمقاطعتي. استخدم سماعات الرأس وإلا فقد أسمع نفسي.",
        "gateway.voice.speakers_usage":
            "الاستخدام: ‎/voice speakers on|off",
        "gateway.skills.human_only":
            "لا يوافق على كتابة مهارة مُجهَّزة إلا إنسان.",
        "platform.discord.command.new.arg_prompt":
            "رسالة أولى اختيارية للمحادثة الجديدة",
    },
}
