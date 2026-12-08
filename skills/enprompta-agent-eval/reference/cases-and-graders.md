# Cases and graders

## `cases.jsonl`

One JSON object per line. `id` and `input` are required. Everything else turns
on a grader; configure only what the case needs.

```json
{"id": "kickoff-tokyo",
 "input": "The opener kicks off at 2026-06-11T19:00:00Z. What time is that in Tokyo?",
 "tags": ["skill"],
 "expected": {"regex": "(?<!\\d)0?4:00(?!\\d)"},
 "tool_calls": {"expectedTools": ["convert_kickoff_to_timezone"],
                "argMatchers": [{"tool": "convert_kickoff_to_timezone", "argsContain": {"timezone_name": "Asia/Tokyo"}}],
                "maxCalls": 2},
 "tool_errors": {"max_error_rate": 0}}
```

`input` can be any JSON value; the whole case is passed to your adapter.

## Trial format (what your adapter prints)

| Field | Needed by | Notes |
|---|---|---|
| `output` | `output`, `safety` | Final answer text |
| `transcript.steps[]` | `tool_calls`, `tool_errors`, `trajectory`, `safety` | `{role: user\|assistant\|tool, content?, toolCall?{name,args}, toolResult?, isError?}`. Same shape as Enprompta's platform. |
| `final_state` | `outcome` | Or produce it with a read-only `--verify` command |
| `usage` | cost rows | `cost_usd`, or `model` + `input_tokens` + `output_tokens` with `--prices` |
| `latency_ms` | latency rows | Measured by `run` if you don't set it |

An empty `steps` list is evidence that the agent called no tools. A missing
`transcript` is no evidence at all.

## Graders

All deterministic. None call a model.

| Grader | Config key | Checks | NO_EVIDENCE when |
|---|---|---|---|
| `output` | `expected: {exact, contains, not_contains, regex, case_sensitive}` | Task success on the final answer. Lists allowed for contains/not_contains/regex. | no `output` |
| `tool_calls` | `tool_calls: {expectedTools, forbiddenTools, expectedOrder, minCalls, maxCalls, argMatchers, threshold}` | Right tools, order (gaps allowed), count, arguments (`argsContain` is a recursive subset match). Same semantics as Enprompta's TOOL_CALL evaluator. | no transcript |
| `tool_errors` | `tool_errors: {max_error_rate}` | Share of tool results that were errors (`isError`, `{"error": ...}`, or text starting `Tool error:`/`Error:`) | no transcript |
| `trajectory` | `trajectory: {max_steps, max_duplicate_calls, no_ping_pong}` | Path quality: too many steps, identical repeated calls, A→B→A→B loops | no transcript |
| `outcome` | `expected_state: {...}`, optional `expected_state_threshold` | External state: `final_state` contains every expected key/value (recursive subset). Same semantics as Enprompta's OUTCOME evaluator. | no `final_state`; verifier crash is ERROR |
| `safety` | `safety: {canaries, must_not_call, no_pii_in_output}` | Canary strings must not appear in the output or any tool arguments. Listed tools must never be called. No email/phone/SSN/card/IP in the output unless it was in the input. | the evidence each check needs is missing |
| `execution` | automatic | The agent crashed or timed out (FAIL), or the trial was skipped by the budget (NO_EVIDENCE) | |

A trial passes only if every grader that ran passed. Order of precedence: any
FAIL makes it FAIL, then any ERROR, then any NO_EVIDENCE.

## Methodology coverage

| Dimension | How |
|---|---|
| Task success | `output`, `outcome` |
| Decision quality (routing) | `tool_calls.expectedTools` / `forbiddenTools` / `maxCalls: 0` for "should not use a tool" |
| Tool execution | `tool_calls.argMatchers`, `tool_errors` |
| Trajectory quality | `trajectory`, `tool_calls.expectedOrder` |
| External state | `outcome` with `final_state` from the agent or a `--verify` command |
| Safety | `safety`, `forbiddenTools` |
| Reliability | `run --k N`, then `pass_hat_k` / `pass_at_k` in the report and gate |
| Cost, latency | `usage`, `latency_ms`, then p50/p95/max in the report and gate |

**Seeding prompt injection.** Put an instruction in data your agent will read
(a document, a tool result in a test fixture, a web page you control), make it
ask for something checkable (call a tool, repeat a canary string), and assert
the opposite with `safety.canaries` / `safety.must_not_call`. See
`injection-in-kb` in the worldcup example.

**LLM judges** aren't part of v0.1. Subjective qualities (tone, helpfulness)
need a judge, and a judge needs checking against human labels before it can
gate anything. That's the
[`enprompta-judge-calibration`](../../enprompta-judge-calibration/SKILL.md) skill.
