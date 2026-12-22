/**
 * A slow tool for the DSHAgent cancel example.
 *
 * The tool sleeps for the requested number of seconds and listens to the
 * execution signal, so DSH can abort it as soon as a cancel reaches the
 * runtime.
 */

import { defineTool } from '@deepseek-ai/dsh-tools'

export const name = 'sleep-tool'
export const inject = ['tools']

const MAX_SECONDS = 120

export function apply(ctx) {
  ctx.tools.register(defineTool({
    name: 'sleep',
    description: 'Sleep for the given number of seconds, then report how long the sleep lasted. '
      + 'Use it when the user asks to wait or pause.',
    parameters: {
      seconds: {
        type: 'number',
        required: true,
        description: `How long to sleep, in seconds (1-${MAX_SECONDS}).`,
      },
    },
    output: {
      schema: { type: 'string' },
      render: (_args, value) => [{ type: 'text', text: value }],
    },
    async execute(args, exec) {
      const requested = Number(args.seconds)
      const seconds = Math.min(Math.max(Number.isFinite(requested) ? requested : 1, 1), MAX_SECONDS)
      exec.signal.throwIfAborted()
      await new Promise((resolve, reject) => {
        const timer = setTimeout(resolve, seconds * 1000)
        exec.signal.addEventListener('abort', () => {
          clearTimeout(timer)
          reject(new Error(`sleep was cancelled: ${JSON.stringify(exec.signal.reason ?? null)}`))
        }, { once: true })
      })
      return `slept for ${seconds} seconds`
    },
  }))
}
