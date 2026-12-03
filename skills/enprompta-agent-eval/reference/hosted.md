# Optional: send results to Enprompta

Local runs are complete on their own. Uploading adds run history in the
dashboard, alongside traces. The rest of the hosted loop is described below.

```bash
export ENPROMPTA_API_KEY=ep_...        # needs traces:write (the default scope on new keys)
python scripts/agent_eval.py upload --cases cases.jsonl --trials runs/full/trials.jsonl \
  --grades runs/full/grades.jsonl --name "support-agent v2 (main@abc123)"          # dry run: shows what would be sent
python scripts/agent_eval.py upload ... --send                                       # actually send
```

- **Endpoint:** `POST /api/v1/evaluations/runs` (default base `https://enprompta.com`, override with `--base-url` or `ENPROMPTA_BASE_URL`).
- **What's sent:** one row per trial with its redacted input and output, per-grader scores and reasons, latency, and the aggregate pass rate. pass@k and pass^k are sent as `reliability:pass^k` / `reliability:pass@k` scorer entries.
- **Mapping:** NO_EVIDENCE and ERROR trials are sent as *errored* examples whose error text starts with the verdict. The endpoint doesn't have verdict fields yet.
- **Not sent:** transcripts, final state, usage, your cases file.
- Pick a specific `--name`. Runs with the same name are grouped together.

Further hosted steps with the [`enprompta`](../../enprompta/SKILL.md) skill (some need a Pro workspace):

- Read production traces to find new cases: `enprompta trace list`, `enprompta trace get <id>` (`traces:read`).
- Push failing cases into a shared dataset: `POST /api/v1/datasets/<id>/items` (`datasets:write`).
