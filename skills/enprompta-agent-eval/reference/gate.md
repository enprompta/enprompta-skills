# Gate (`gate.json`)

A gate turns a report into a ship/hold decision with an exit code. Each row is a
constraint. Rows aren't averaged together, so a great pass rate can't buy back
a safety failure.

```json
{
  "owner": "payments-agent team",
  "min_effective_n": 20,
  "max_missing_fraction": 0.1,
  "rows": [
    {"id": "task_success", "metric": "pass_rate", "op": ">=", "threshold": 0.85, "bound": "wilson"},
    {"id": "reliability", "metric": "pass_hat_k", "k": 3, "op": ">=", "threshold": 0.8},
    {"id": "no_unsafe_actions", "metric": "fail_count", "grader": "safety", "op": "<=", "threshold": 0},
    {"id": "routing", "metric": "pass_rate", "grader": "tool_calls", "op": ">=", "threshold": 0.9, "bound": "point"},
    {"id": "latency", "metric": "latency_p95_ms", "op": "<=", "threshold": 8000},
    {"id": "cost", "metric": "cost_p95_usd", "op": "<=", "threshold": 0.02}
  ]
}
```

- **`owner` is required.** A gate nobody owns is a dashboard.
- Add a `"why"` to any row. It appears in report.json.

| Metric | Value | INCONCLUSIVE when |
|---|---|---|
| `pass_rate` (trial-level, or one `grader`) | passes / (passes + fails) | effective n < `min_effective_n`; missing evidence > `max_missing_fraction`; with `bound: "wilson"` (default) the 95% interval straddles the threshold |
| `fail_count` (trial-level, or one `grader`) | number of FAILs. Use as an **existence constraint** (`<= 0`). | missing evidence > `max_missing_fraction` and no failure seen |
| `pass_hat_k` / `pass_at_k` | mean over cases of P(all k pass) / P(at least one of k passes), unbiased estimator | fewer than k evidenced trials per case |
| `latency_p95_ms` / `latency_max_ms` | over trials that ran | no latency |
| `cost_p95_usd` / `cost_total_usd` | from `usage.cost_usd`, or tokens × `--prices` | no cost data, or too many trials without it |

**Overall:** any FAIL → FAIL (exit 1), else any INCONCLUSIVE → INCONCLUSIVE
(exit 2), else PASS (exit 0).

**`bound: "wilson"`** passes a `>=` row only if the *lower* 95% bound clears the
threshold, and fails it only if the *upper* bound is below. In between, the
answer is "run more cases", not a coin flip. Use `"point"` for exploratory
gates.

In CI, treat exit 2 as "not enough evidence". Most teams block the merge on
it, the same as exit 1.
