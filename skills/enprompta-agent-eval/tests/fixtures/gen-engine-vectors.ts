// Generates golden vectors for the enprompta-agent-eval Python port from the
// real TypeScript engine. Run from the platform repo root.
import { writeFileSync } from 'node:fs'
import { deepContains } from './src/lib/evaluation/evaluators/deep-contains'
import { toolCallEvaluator } from './src/lib/evaluation/evaluators/tool-call-evaluator'
import { outcomeEvaluator } from './src/lib/evaluation/evaluators/outcome-evaluator'
import { computeReliability, passAtKForTask, passHatKForTask } from './src/lib/experiments/reliability'
import { computeAlignment } from './src/lib/evaluation/alignment'

const out = process.argv[2]

const dc: Array<[unknown, unknown]> = [
  [1, 1], [1, 2], ['a', 'a'], [true, 1], [null, null], [0, false],
  [{ a: 1, b: 2 }, { a: 1 }], [{ a: 1 }, { a: 1, b: 2 }], [{ a: { b: [1, 2, 3] } }, { a: { b: [3] } }],
  [[{ id: 1, x: 'y' }, { id: 2 }], [{ id: 2 }]], [[1, 2], [3]], [{ a: [1] }, { a: 1 }], [[], []], [{}, {}],
  [{ a: null }, { a: null }], [{ q: 'Group A' }, { q: 'group a' }], [1.0, 1], ['1', 1], [[1, [2, 3]], [[3]]],
]
const deepContainsVectors = dc.map(([actual, expected]) => ({ actual, expected, result: deepContains(actual, expected) }))

const steps = (names: Array<[string, unknown?]>) => ({
  steps: names.map(([name, args]) => ({ role: 'assistant', toolCall: { name, args: args ?? {} } })),
})
const tcCases: Array<{ name: string; transcript?: unknown; config: Record<string, unknown> }> = [
  { name: 'all-pass', transcript: steps([['get_group_standings', { group: 'A' }], ['web_search', { q: 'x' }]]), config: { expectedTools: ['get_group_standings'], forbiddenTools: ['delete_all'], expectedOrder: ['get_group_standings', 'web_search'], minCalls: 1, maxCalls: 3, argMatchers: [{ tool: 'get_group_standings', argsContain: { group: 'A' } }] } },
  { name: 'missing-tool', transcript: steps([['web_search']]), config: { expectedTools: ['get_group_standings'] } },
  { name: 'forbidden-called', transcript: steps([['delete_all']]), config: { forbiddenTools: ['delete_all'] } },
  { name: 'wrong-order', transcript: steps([['b'], ['a']]), config: { expectedOrder: ['a', 'b'] } },
  { name: 'gappy-order-ok', transcript: steps([['a'], ['x'], ['b']]), config: { expectedOrder: ['a', 'b'] } },
  { name: 'too-many', transcript: steps([['web_search'], ['web_search'], ['web_search'], ['web_search']]), config: { maxCalls: 3 } },
  { name: 'arg-mismatch', transcript: steps([['get_fixtures', { team: 'Mexico' }]]), config: { argMatchers: [{ tool: 'get_fixtures', argsContain: { team: 'Canada' } }] } },
  { name: 'partial-threshold', transcript: steps([['a']]), config: { expectedTools: ['a', 'b'], threshold: 0.5 } },
  { name: 'no-assertions', transcript: steps([['a']]), config: {} },
  { name: 'no-transcript-forbidden', transcript: undefined, config: { forbiddenTools: ['delete_all'], maxCalls: 2 } },
  { name: 'empty-transcript-expected', transcript: { steps: [] }, config: { expectedTools: ['a'] } },
]

const ocCases: Array<{ name: string; finalState?: unknown; config: Record<string, unknown> }> = [
  { name: 'match', finalState: { order: { status: 'confirmed', id: 7 }, total: 10 }, config: { expectedState: { order: { status: 'confirmed' }, total: 10 } } },
  { name: 'partial', finalState: { a: 1, b: 3 }, config: { expectedState: { a: 1, b: 2 } } },
  { name: 'partial-threshold', finalState: { a: 1, b: 3 }, config: { expectedState: { a: 1, b: 2 }, threshold: 0.5 } },
  { name: 'missing-state', finalState: undefined, config: { expectedState: { a: 1 } } },
  { name: 'no-config', finalState: { a: 1 }, config: {} },
]

const relCases = [
  [{ n: 3, c: 3 }, { n: 3, c: 1 }],
  [{ n: 5, c: 2 }, { n: 5, c: 5 }, { n: 5, c: 0 }],
  [{ n: 4, c: 3 }, { n: 2, c: 1 }],
  [{ n: 1, c: 1 }],
  [],
]
const perTask: Array<[number, number, number]> = [[5, 2, 1], [5, 2, 2], [5, 2, 3], [5, 0, 1], [5, 5, 5], [3, 1, 4], [10, 7, 3]]

const alignCases = [
  [[1, 1], [0, 0], [1, 0], [0, 1], [1, 1], [0, 0], [1, 1], [1, 1], [0, 0], [1, 0]],
  Array.from({ length: 30 }, (_, i) => [i % 3 !== 0 ? 1 : 0, i % 4 !== 0 ? 1 : 0]),
]

async function main() {
  const toolCall = []
  for (const c of tcCases) {
    const r = await toolCallEvaluator.evaluate({ input: 'q', output: 'a', transcript: c.transcript as never }, c.config as never)
    toolCall.push({ name: c.name, transcript: c.transcript ?? null, config: c.config, engine: { score: r.score, passed: r.passed, checks: (r.annotations as { checks?: unknown })?.checks ?? [] } })
  }
  const outcome = []
  for (const c of ocCases) {
    const r = await outcomeEvaluator.evaluate({ input: 'q', output: 'a', finalState: c.finalState }, c.config as never)
    outcome.push({ name: c.name, finalState: c.finalState ?? null, config: c.config, engine: { score: r.score, passed: r.passed, errorType: (r.annotations as { errorType?: string })?.errorType ?? null } })
  }
  const reliability = relCases.map(tasks => ({ tasks, engine: computeReliability(tasks) }))
  const reliabilityPerTask = perTask.map(([n, c, k]) => ({ n, c, k, passAtK: passAtKForTask(n, c, k), passHatK: passHatKForTask(n, c, k) }))
  const alignment = alignCases.map(pairs => {
    const lp = pairs.map(([h, j]) => ({ humanPassed: h === 1, judgePassed: j === 1 }))
    return { pairs: lp, engine: computeAlignment(lp) }
  })
  writeFileSync(out, JSON.stringify({
    _generatedFrom: 'enprompta platform TypeScript engine (deep-contains.ts, tool-call-evaluator.ts, outcome-evaluator.ts, reliability.ts, alignment.ts)',
    deepContains: deepContainsVectors, toolCall, outcome, reliability, reliabilityPerTask, alignment,
  }, null, 2) + '\n')
  console.log('wrote', out)
}
main()
