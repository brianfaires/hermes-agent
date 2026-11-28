import { textWithoutReferenceLines } from '@/components/assistant-ui/reference-kinds'
import { type ChatMessage, chatMessageText } from '@/lib/chat-messages'
import { isLiveTailReplyId } from '@/lib/spoken-reply'

import { chatPartsEquivalent } from './message-equivalence'

/**
 * True when `next` is a pure forward extension of the previous *answer* text.
 * Empty previous answer never accepts a dump as an extension — that is how the
 * mid-turn inflight flat dump used to sandwich structured rows (#76444).
 */
export function isStrictAnswerTextExtension(next: string, previous: string): boolean {
  const n = next.trim()
  const p = previous.trim()

  if (!p || !n) {
    return false
  }

  return n.startsWith(p)
}

/** A folded tool-turn bubble's answer: its text after the last tool call. */
export function replyAfterLastTool(message: ChatMessage): string {
  const lastTool = message.parts.findLastIndex(part => part.type === 'tool-call')

  return chatMessageText({ ...message, parts: message.parts.slice(lastTool + 1) })
}

const spokenText = (message: ChatMessage) =>
  message.parts
    .flatMap(part => (part.type === 'text' ? [part.text] : []))
    .join(' ')
    .replace(/\s+/g, ' ')

/**
 * Whether a committed bubble already holds the reply a stale live snapshot was
 * streaming. History folds a tool turn's narration, tools and answer into one
 * bubble while the snapshot carries the turn's whole text, so compare the
 * bubble's text with whitespace collapsed. The bubble must end in a reply: a
 * mid-turn commit ends on a tool call and the turn is still running.
 */
export function committedReplyCovers(message: ChatMessage, snapshot: string): boolean {
  return (
    Boolean(replyAfterLastTool(message).trim()) &&
    isStrictAnswerTextExtension(spokenText(message), snapshot.replace(/\s+/g, ' '))
  )
}

const promptText = (message: ChatMessage | undefined) =>
  message ? textWithoutReferenceLines(chatMessageText(message)).trim() : ''

function committedPartContent(part: ChatMessage['parts'][number]): Record<string, unknown> {
  if (part.type !== 'tool-call') {
    return { ...part }
  }

  // History uses stored-row clocks; the wire can use local receipt clocks.
  // Normalize only those clocks and the two builders' empty metadata defaults.
  return {
    ...part,
    timestamp: undefined,
    completedAt: undefined,
    storedResultToolName: part.storedResultToolName ?? part.toolName,
    toolResultMetadata: part.toolResultMetadata ?? {}
  }
}

function committedPartsEquivalent(stored: ChatMessage['parts'][number], live: ChatMessage['parts'][number]): boolean {
  const a = committedPartContent(stored)
  const b = committedPartContent(live)

  // These are JSON transcript/wire values. Unlike paint equality, replacing
  // a stored row requires its actual result and nested content, not presence.
  // Different nested key order conservatively keeps both rows.
  return Object.keys({ ...a, ...b }).every(key => JSON.stringify(a[key]) === JSON.stringify(b[key]))
}

/** A plain reply at the same durable prompt occurrence, before completion arrives. */
function pageReplySharingLiveOccurrence(
  page: ChatMessage[],
  committedNew: (message: ChatMessage) => boolean,
  live: ChatMessage,
  liveMessages: ChatMessage[]
): number {
  if (live.role !== 'assistant' || live.hidden || live.error || !isLiveTailReplyId(live.id)) {
    return -1
  }

  const liveIndex = liveMessages.indexOf(live)
  const promptIndex = liveMessages.findLastIndex((row, index) => index < liveIndex && row.role === 'user')
  const prompt = liveMessages[promptIndex]

  const pagePrompt = page.findIndex(
    row =>
      row.role === 'user' &&
      prompt &&
      (row.id === prompt.id || (prompt.rowId !== undefined && row.rowId === prompt.rowId))
  )

  if (pagePrompt < 0) {
    return -1
  }

  const end = page.findIndex((row, index) => index > pagePrompt && row.role === 'user')
  const replies = page.slice(pagePrompt + 1, end < 0 ? undefined : end)
  const localReplies = liveMessages.slice(promptIndex + 1, liveIndex + 1)
  const stored = replies[0]
  const text = chatMessageText(live)
  const storedText = stored ? chatMessageText(stored) : ''

  // Hidden directives/steering or multiple segments make text pairing ambiguous.
  // Structural folds retain their existing reconciliation; never discard their parts.
  if (
    replies.length !== 1 ||
    localReplies.length !== 1 ||
    stored.role !== 'assistant' ||
    stored.hidden ||
    stored.error ||
    !committedNew(stored) ||
    stored.parts.some(part => part.type !== 'text') ||
    !text ||
    !storedText ||
    !(text.startsWith(storedText) || storedText.startsWith(text))
  ) {
    return -1
  }

  return pagePrompt + 1
}

/** Keep a paired raw cursor beside its committed row, before any later prompt. */
function withLiveReplyOccurrence(linked: ChatMessage[], storedId: string, live: ChatMessage): ChatMessage[] {
  const paired = linked.map(row => (row.id === storedId ? { ...row, liveReplyId: live.id } : row))

  if (paired.some(row => row.id === live.id)) {
    return paired
  }

  const anchor = paired.findIndex(row => row.id === storedId)

  return [...paired.slice(0, anchor + 1), live, ...paired.slice(anchor + 1)]
}

/** Carry a known local pairing across REST pages that omit display metadata. */
function preserveLiveReplyOccurrences(
  page: ChatMessage[],
  liveMessages: ChatMessage[],
  baselineById: Map<string, ChatMessage>
): ChatMessage[] {
  let linked = page

  for (const stored of page) {
    const previous = baselineById.get(stored.id)
    const live = liveMessages.find(row => row.id === previous?.liveReplyId)

    if (!live) {
      continue
    }

    const occurrence = liveMessages.filter(row => row.id !== stored.id)
    const index = pageReplySharingLiveOccurrence(page, row => row.id === stored.id, live, occurrence)

    if (index >= 0) {
      linked = withLiveReplyOccurrence(linked, page[index].id, live)
    }
  }

  return linked
}

/** Preserve the committed tail and bind its display to the raw live occurrence. */
export function linkLiveReplyOccurrences(
  page: ChatMessage[],
  liveMessages: ChatMessage[],
  committedNew: (message: ChatMessage) => boolean,
  baselineById: Map<string, ChatMessage>
): ChatMessage[] {
  let linked = preserveLiveReplyOccurrences(page, liveMessages, baselineById)

  for (const live of liveMessages.filter(row => row.pending)) {
    const index = pageReplySharingLiveOccurrence(page, committedNew, live, liveMessages)

    if (index >= 0) {
      linked = withLiveReplyOccurrence(linked, page[index].id, live)
    }
  }

  return linked
}

/**
 * Where a transcript page already commits a still-streaming live reply, or -1.
 *
 * A re-attach reads the persisted page over REST while the turn's events ride
 * the socket, so the page can carry the turn's final row before its
 * `message.complete` reaches the live row. Placing the live row beside that
 * bubble paints the reply twice until the completion lands. The live row keeps
 * the turn: its late deltas and the completion still find it by id, while a
 * dropped live row would be re-seeded by the next delta. So it takes the
 * committed bubble's place. `committedNew` admits only page bubbles that are
 * new since the baseline and not themselves live; the bubble must follow the
 * live row's own prompt, end in a reply, and say exactly what the live row
 * says. A live row still short of the stored text keeps both: its tail may
 * never arrive (a completion lost to a reconnect), and only the committed
 * bubble holds the whole reply.
 */
export function pageReplyCommittingLiveRow(
  page: ChatMessage[],
  committedNew: (message: ChatMessage) => boolean,
  live: ChatMessage,
  liveMessages: ChatMessage[]
): number {
  if (live.role !== 'assistant' || live.pending !== true || live.error || !isLiveTailReplyId(live.id)) {
    return -1
  }

  const ownPrompt = liveMessages.slice(0, liveMessages.indexOf(live)).findLast(message => message.role === 'user')
  const pagePrompt = page.findLastIndex(message => message.role === 'user')

  if (pagePrompt < 0 || !promptText(ownPrompt) || promptText(ownPrompt) !== promptText(page[pagePrompt])) {
    return -1
  }

  const storedPrompt = page[pagePrompt]

  if (ownPrompt?.rowId !== undefined && storedPrompt.rowId !== undefined && ownPrompt.rowId !== storedPrompt.rowId) {
    return -1
  }

  // Legacy optimistic prompts have no durable id yet. Equal words alone do
  // not pair a resend: its occurrence among prompts must agree as well.
  if (
    ownPrompt?.id !== storedPrompt.id &&
    ownPrompt?.rowId === undefined &&
    liveMessages.slice(0, liveMessages.indexOf(live)).filter(row => row.role === 'user').length !==
      page.slice(0, pagePrompt + 1).filter(row => row.role === 'user').length
  ) {
    return -1
  }

  const said = spokenText(live).trim()

  return page.findIndex(
    (message, index) =>
      index > pagePrompt &&
      message.role === 'assistant' &&
      committedNew(message) &&
      !message.error &&
      message.parts.every(
        part => part.type === 'text' || live.parts.some(local => committedPartsEquivalent(part, local))
      ) &&
      Boolean(replyAfterLastTool(message).trim()) &&
      spokenText(message).trim() === said
  )
}
