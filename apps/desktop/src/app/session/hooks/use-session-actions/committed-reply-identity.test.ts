import { expect, it } from 'vitest'

import type { ChatMessage } from '@/lib/chat-messages'

import { linkLiveReplyOccurrences, pageReplyCommittingLiveRow } from './committed-reply'
import { chatPartsEquivalent } from './message-equivalence'

// Shapes from toolPartFromStoredCall/applyStoredToolResultToParts and
// upsertToolPart: persisted-row versus receipt clocks, plus their metadata
// defaults. Source-derived fixture, not an A7 capture or executed hydration.
function recoveredTurn() {
  const args = { command: 'echo reconnect' }
  const prompt: ChatMessage = {
    id: '18-user',
    rowId: 18,
    role: 'user',
    parts: [{ type: 'text', text: 'across a drop' }]
  }
  const call = {
    type: 'tool-call' as const,
    toolCallId: 'call-1',
    toolName: 'terminal',
    args,
    argsText: '{"command":"echo reconnect"}',
    isError: false
  }
  const storedParts = [
    {
      ...call,
      timestamp: 2,
      completedAt: 3,
      storedResultToolName: 'terminal',
      result: { output: 'reconnect', exit_code: 0 },
      toolResultMetadata: undefined
    }
  ]
  const liveParts = [
    {
      ...call,
      args: { command: 'echo reconnect' },
      timestamp: 2.125,
      completedAt: 3.25,
      result: { output: 'reconnect', exit_code: 0 },
      toolResultMetadata: {}
    }
  ]
  const stored: ChatMessage = {
    id: '19-assistant',
    rowId: 19,
    role: 'assistant',
    parts: [
      { type: 'text', text: 'Narrating before the drop', sourceRowId: 19 },
      ...storedParts,
      { type: 'text', text: 'Answer across the drop', sourceRowId: 21 }
    ]
  }
  const live: ChatMessage = {
    id: 'assistant-stream-recovered',
    role: 'assistant',
    pending: true,
    recovered: true,
    parts: [
      { type: 'text', text: 'Narrating before the drop' },
      ...liveParts,
      { type: 'text', text: 'Answer across the drop' }
    ]
  }

  return { prompt, stored, live }
}

it('recognizes a completed tool reply despite persisted-row and wire receipt clocks', () => {
  const { prompt, stored, live } = recoveredTurn()

  expect(stored.parts[1]).toMatchObject({ timestamp: 2, completedAt: 3 })
  expect(live.parts[1]).toMatchObject({ timestamp: 2.125, completedAt: 3.25 })
  expect(chatPartsEquivalent(stored.parts[1], live.parts[1])).toBe(false)
  expect(pageReplyCommittingLiveRow([prompt, stored], () => true, live, [prompt, live])).toBe(1)
})

it.each([
  ['start time', { timestamp: 2.5 }],
  ['end time / elapsed duration', { completedAt: 4 }]
])('still repaints a tool when its %s changes', (_label, timing) => {
  const { stored } = recoveredTurn()
  const tool = stored.parts[1]

  expect(chatPartsEquivalent(tool, { ...tool, ...timing })).toBe(false)
})

it.each([
  ['call id', { toolCallId: 'other-call' }],
  ['tool name', { toolName: 'read_file' }],
  ['serialized arguments', { argsText: '{"command":"pwd"}' }],
  ['structured arguments', { args: { command: 'pwd' } }],
  ['result body', { result: { output: 'different output', exit_code: 0 } }],
  ['missing result', { result: undefined }],
  ['error flag', { isError: true }],
  ['clarify binding', { clarifyRequestId: 'another-request' }],
  ['result metadata', { toolResultMetadata: { inline_diff: '+ stored-only change' } }],
  ['wrapped result tool name', { storedResultToolName: 'read_file' }]
])('keeps stored content when the %s differs, even with equal clocks', (_label, changed) => {
  const { prompt, stored, live } = recoveredTurn()
  // Equal clocks ensure this control cannot pass merely on the old clock gate.
  stored.parts[1] = { ...stored.parts[1], timestamp: 2.125, completedAt: 3.25, ...changed }

  expect(pageReplyCommittingLiveRow([prompt, stored], () => true, live, [prompt, live])).toBe(-1)
})

it.each([null, false, 0, ''])('keeps a stored result when the live result is %j', result => {
  const { prompt, stored, live } = recoveredTurn()
  live.parts[1] = { ...live.parts[1], timestamp: 2, completedAt: 3, result } as ChatMessage['parts'][number]

  expect(pageReplyCommittingLiveRow([prompt, stored], () => true, live, [prompt, live])).toBe(-1)
})

it('keeps other stored content absent from or different in the live row', () => {
  const { prompt, stored, live } = recoveredTurn()
  stored.parts.unshift({ type: 'reasoning', text: 'Stored reasoning' })
  live.parts.unshift({ type: 'reasoning', text: 'Different reasoning' })

  expect(pageReplyCommittingLiveRow([prompt, stored], () => true, live, [prompt, live])).toBe(-1)

  stored.parts[0] = { type: 'image', image: 'https://example.invalid/stored.png' }
  live.parts.shift()
  expect(pageReplyCommittingLiveRow([prompt, stored], () => true, live, [prompt, live])).toBe(-1)
})

it('keeps distinct nested data even when its primitive fields agree', () => {
  const { prompt, stored, live } = recoveredTurn()
  live.parts[1] = { ...live.parts[1], timestamp: 2, completedAt: 3 }
  stored.parts.unshift({ type: 'data', name: 'artifact', data: { value: 'stored' } })
  live.parts.unshift({ type: 'data', name: 'artifact', data: { value: 'local' } })

  expect(pageReplyCommittingLiveRow([prompt, stored], () => true, live, [prompt, live])).toBe(-1)
})

it('keeps the full stored answer when the live text is still short', () => {
  const { prompt, stored, live } = recoveredTurn()
  live.parts[live.parts.length - 1] = { type: 'text', text: 'Answer across' }

  expect(pageReplyCommittingLiveRow([prompt, stored], () => true, live, [prompt, live])).toBe(-1)
})

it('does not pair identical prompt words from a different durable occurrence', () => {
  const { prompt, stored, live } = recoveredTurn()
  const otherPrompt = { ...prompt, id: '28-user', rowId: 28 }

  expect(pageReplyCommittingLiveRow([otherPrompt, stored], () => true, live, [prompt, live])).toBe(-1)
})

it('does not pair a repeated optimistic prompt with an earlier occurrence', () => {
  const { prompt, stored, live } = recoveredTurn()
  const optimistic = { ...prompt, id: 'user-optimistic', rowId: undefined }

  expect(pageReplyCommittingLiveRow([prompt, stored], () => true, live, [prompt, optimistic, live])).toBe(-1)
})

it('does not replace an old or errored stored reply', () => {
  const { prompt, stored, live } = recoveredTurn()

  expect(pageReplyCommittingLiveRow([prompt, stored], () => false, live, [prompt, live])).toBe(-1)
  expect(
    pageReplyCommittingLiveRow([prompt, { ...stored, error: 'stored failure' }], () => true, live, [prompt, live])
  ).toBe(-1)
})

it('retains the full plain committed tail and its live occurrence pairing', () => {
  const { prompt, stored, live } = recoveredTurn()
  stored.parts = [{ type: 'text', text: 'The complete stored answer' }]
  live.parts = [{ type: 'text', text: 'The complete' }]

  expect(linkLiveReplyOccurrences([prompt, stored], [prompt, live], () => true, new Map())).toEqual([
    prompt,
    { ...stored, liveReplyId: live.id },
    live
  ])
})
