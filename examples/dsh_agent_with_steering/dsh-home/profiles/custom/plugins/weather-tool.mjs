/**
 * A slow weather lookup for the DSHAgent steering example.
 *
 * The tool waits two seconds before returning, so a steering message can
 * arrive while it is still running. The report matches the weather tool used
 * by the LlmAgent, ClaudeAgent and LangGraphAgent steering examples.
 */

import { defineTool } from '@deepseek-ai/dsh-tools'

export const name = 'weather-tool'
export const inject = ['tools']

const LOOKUP_SECONDS = 2

const WEATHER = {
  Beijing: { city: 'Beijing', temperature: '25°C', condition: 'Sunny', humidity: '60%' },
  Shanghai: { city: 'Shanghai', temperature: '20°C', condition: 'Sunny', humidity: '80%' },
}

export function apply(ctx) {
  ctx.tools.register(defineTool({
    name: 'get_weather_report',
    description: 'Get the current weather report for one city. The lookup takes about two seconds.',
    parameters: {
      city: {
        type: 'string',
        required: true,
        description: 'City name, for example Beijing or Shanghai.',
      },
    },
    output: {
      // The output schema uses the DSH value schema DSL: `required` sits on
      // each property and `additionalProperties` must be explicit.
      schema: {
        type: 'object',
        additionalProperties: false,
        properties: {
          city: { type: 'string', required: true },
          temperature: { type: 'string', required: true },
          condition: { type: 'string', required: true },
          humidity: { type: 'string', required: true },
        },
      },
      render: (_args, value) => [{ type: 'text', text: JSON.stringify(value) }],
    },
    async execute(args) {
      await new Promise((resolve) => setTimeout(resolve, LOOKUP_SECONDS * 1000))
      return WEATHER[args.city] ?? {
        city: args.city,
        temperature: 'Unknown',
        condition: 'Data not available',
        humidity: 'Unknown',
      }
    },
  }))
}
