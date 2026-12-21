/**
 * DSH plugin example: register a custom weather tool from the local profile.
 */

import { defineTool } from '@deepseek-ai/dsh-tools'

export const name = 'weather-tool'
export const inject = ['tools']

const WEATHER_DATA = {
  Beijing: { city: 'Beijing', temperature: '25°C', condition: 'Sunny' },
  Shanghai: { city: 'Shanghai', temperature: '20°C', condition: 'Cloudy' },
}

export function apply(ctx) {
  ctx.tools.register(defineTool({
    name: 'get_weather_report',
    description: 'Get the current weather report for one city.',
    parameters: {
      city: {
        type: 'string',
        required: true,
        description: 'City name, for example Beijing or Shanghai.',
      },
    },
    output: {
      schema: {
        type: 'object',
        additionalProperties: false,
        properties: {
          city: { type: 'string', required: true },
          temperature: { type: 'string', required: true },
          condition: { type: 'string', required: true },
        },
      },
      render: (_args, value) => [{ type: 'text', text: JSON.stringify(value) }],
    },
    async execute(args) {
      return WEATHER_DATA[args.city] ?? {
        city: args.city,
        temperature: 'Unknown',
        condition: 'Unknown',
      }
    },
  }))
}
