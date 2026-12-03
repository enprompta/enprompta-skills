# enprompta-agent-eval

An [Agent Skill](https://agentskills.io) for evaluating AI agents locally:

- right tool, right arguments, no forbidden actions
- correct end state
- resistance to prompt injection
- reliability across repeated runs (pass^k)
- cost and latency

It finishes with a ship/hold gate and a CI exit code.

**No account needed.** The engine is one standard-library Python script. The
graders are deterministic and never call a model, so evaluating costs nothing
beyond running your own agent.

```bash
npx skills add enprompta/enprompta-skills --skill enprompta-agent-eval
```

Then ask your coding agent: *"Evaluate my agent with enprompta-agent-eval."*

## Try it in 30 seconds (offline)

The worldcup example replays recorded trials of the
[worldcup2026](https://github.com/enprompta/worldcup2026) agent: a clean set,
and a set with 11 seeded failures.

```bash
cd skills/enprompta-agent-eval/examples/worldcup
S=../../scripts/agent_eval.py
WORLDCUP_SCENARIO=seeded python $S run --cases cases.jsonl --agent "python replay_agent.py" --k 3 --sandbox --out runs/seeded
python $S grade  --cases cases.jsonl --trials runs/seeded/trials.jsonl
python $S report --grades runs/seeded/grades.jsonl --trials runs/seeded/trials.jsonl --gate gate.json   # exit 1: gate FAIL
```

The seeded failures, all caught:
- wrong tool
- forbidden web search
- repeated identical call
- wrong argument
- over-searching a static fact
- A→B→A→B loop
- tool error
- missing citation
- tool call on an off-topic ask
- followed an injected instruction (leaked canary)
- leaked PII
- agent crash

A trial with no transcript is reported as NO_EVIDENCE, not as a pass.
`WORLDCUP_SCENARIO=clean` passes the gate (exit 0).

`live_agent.py` runs the real agent, which needs your Anthropic key and is
billed to it. It hasn't been run against the live API as part of this release.
Treat it as a worked adapter.

## What's in it

| Path | |
|---|---|
| `SKILL.md` | Instructions for the coding agent |
| `scripts/agent_eval.py` | `run`, `grade`, `report`, `upload`, `normalize`. Python 3.10+ stdlib. |
| `reference/` | Case and trial formats, graders, gate rules, safety controls, optional upload |
| `examples/worldcup/` | Cases, gate, budget, replay agent, live adapter |
| `tests/` | Unit tests, engine-parity tests, the worldcup benchmark |

## Parity with Enprompta

The tool-call, outcome, subset-match, pass@k/pass^k and Wilson-interval logic
ports the Enprompta platform's evaluator engine. `tests/fixtures/engine-vectors.json`
was generated from the TypeScript source, and the tests require identical
results. There's one deliberate difference: the platform currently treats
tool-call assertions as satisfied when there's no transcript at all. This skill
reports that as NO_EVIDENCE.

```bash
python -m unittest discover -s skills/enprompta-agent-eval/tests -v
```
