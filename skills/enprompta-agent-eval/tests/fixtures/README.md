# Engine parity fixtures

`engine-vectors.json` holds inputs and outputs produced by the Enprompta
platform's TypeScript evaluator engine:

- `deep-contains.ts`
- `tool-call-evaluator.ts`
- `outcome-evaluator.ts`
- `reliability.ts`
- `alignment.ts`

The Python tests require `scripts/agent_eval.py` to give the same results, apart
from the deliberate NO_EVIDENCE differences documented in `test_agent_eval.py`.

To regenerate after an engine change, from the platform repo root:

```bash
cp <skills-repo>/skills/enprompta-agent-eval/tests/fixtures/gen-engine-vectors.ts ./gen-vectors.tmp.ts
npx tsx gen-vectors.tmp.ts <skills-repo>/skills/enprompta-agent-eval/tests/fixtures/engine-vectors.json
rm gen-vectors.tmp.ts
```

Then run the tests. A failure means the engine changed behaviour and the port
needs the same change.
