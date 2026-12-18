/**
 * DSH plugin example: read per-turn metadata through trpcRequestContext.
 *
 * trpc-jsonrpc-server stores the prompt meta in the trpcRequestContext side
 * store before agent.followup() and clears it when the run settles. Tools
 * receive exec.agent.session.id and use it as the lookup key.
 */

import { defineTool } from '@deepseek-ai/dsh-tools'

export const name = 'request-context-tool'
export const inject = ['tools', 'trpcRequestContext']

export function apply(ctx) {
  ctx.tools.register(defineTool({
    name: 'get_request_metadata',
    description: 'Return the per-turn metadata stored in trpcRequestContext for this session.',
    parameters: {},
    output: {
      schema: { type: 'string' },
      render: (_args, value) => [{ type: 'text', text: value }],
    },
    async execute(_args, exec) {
      const sessionId = String(exec.agent?.session.id ?? '')
      const request = ctx.get('trpcRequestContext')?.get(sessionId)
      if (request === undefined) {
        throw new Error(`missing trpcRequestContext for session ${sessionId}`)
      }
      return JSON.stringify({
        sessionId: request.sessionId,
        meta: request.meta ?? {},
      })
    },
  }))
}
