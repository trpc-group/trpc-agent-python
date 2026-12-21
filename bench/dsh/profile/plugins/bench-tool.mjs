/**
 * Benchmark tool used by the loop and tools scripts.
 *
 * The mock model requests add_numbers; this profile plugin provides the tool
 * because DSH tools live in JS profile plugins rather than Python tools.
 */

import { defineTool } from '@deepseek-ai/dsh-tools'

export const name = 'bench-tool'
export const inject = ['tools']

export function apply(ctx) {
  ctx.tools.register(defineTool({
    name: 'add_numbers',
    description: 'Add two integers and return the sum.',
    parameters: {
      a: {
        type: 'number',
        required: true,
        description: 'First integer.',
      },
      b: {
        type: 'number',
        required: true,
        description: 'Second integer.',
      },
    },
    output: {
      schema: { type: 'string' },
      render: (_args, value) => [{ type: 'text', text: value }],
    },
    async execute(args) {
      const a = Number(args.a)
      const b = Number(args.b)
      return String(a + b)
    },
  }))
}
