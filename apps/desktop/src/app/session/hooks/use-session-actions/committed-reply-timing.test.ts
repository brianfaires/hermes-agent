import { describe, expect, it } from 'vitest'

import { type ChatMessage, toChatMessages, upsertToolPart } from '@/lib/chat-messages'

import { overlayConcurrentMessageChanges } from './utils'

function recoveredTurn() {
  const args = { command: 'echo reconnect' }
  const page = toChatMessages([
    { role: 'user', content: 'across a drop', row_id: 18, timestamp: 1 },
    { role: 'assistant', content: 'Narrating before the drop', row_id: 19, timestamp: 2,
      tool_calls: [{ id: 'call-1', type: 'function', function: { name: 'terminal', arguments: JSON.stringify(args) } }] },
    { role: 'tool', content: '{"output":"reconnect","exit_code":0}', tool_call_id: 'call-1', tool_name: 'terminal', row_id: 20, timestamp: 3 },
    { role: 'assistant', content: 'Answer across the drop', row_id: 21, timestamp: 4 }
  ])
  const started = upsertToolPart([], { tool_id: 'call-1', name: 'terminal', args }, 'running', 2.125)
  const parts = upsertToolPart(started, {
    tool_id: 'call-1', name: 'terminal', args, result: { output: 'reconnect', exit_code: 0 }
  }, 'complete', 3.125)
  const live: ChatMessage = {
    id: 'assistant-stream-recovered', role: 'assistant', pending: true, recovered: true,
    parts: [{ type: 'text', text: 'Narrating before the drop' }, ...parts,
      { type: 'text', text: 'Answer across the drop' }]
  }
  const baseline: ChatMessage[] = [page[0], { ...live, parts: live.parts.slice(0, -1) }]
  return { page, live, baseline }
}

describe('recovered tool-turn commit reconciliation', () => {
  it('renders one live bubble when history and wire reconstruct different tool times', () => {
    const { page, live, baseline } = recoveredTurn()
    expect(overlayConcurrentMessageChanges(page, baseline, [page[0], live])).toEqual([page[0], live])
  })
})
