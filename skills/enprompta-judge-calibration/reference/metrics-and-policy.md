# Metrics and policy

FAIL, meaning a defect, is the positive class throughout. The costly judge
error is passing something your reviewers would fail.

## Metrics

| Metric | Definition | Interval |
|---|---|---|
| `cohen_kappa` | agreement beyond chance between judge and reviewer consensus | percentile bootstrap, 2,000 resamples, seeded (reproducible) |
| `false_accept_rate` | judge PASS ÷ reviewer FAIL (= 1 − recall on defects) | Wilson |
| `false_reject_rate` | judge FAIL ÷ reviewer PASS | Wilson |
| `agreement` | raw share of items where judge and reviewers agree | Wilson |
| `probe_flip_rate` | flips ÷ usable probes, per kind. A row without `kind` takes the worst kind. | Wilson |
| `self_consistency` | share of repeated items with one verdict on every call | Wilson |

The report also gives precision, recall and F1 on the fail class, the
confusion matrix, Spearman ρ and Kendall τ-b when both sides gave scores, and
Fleiss' κ between reviewers.

- Kappa bands (Landis & Koch): poor < 0.01 ≤ slight ≤ 0.2 < fair ≤ 0.4 <
  moderate ≤ 0.6 < substantial ≤ 0.8 < almost perfect.
- These are the same functions the Enprompta platform uses for its judge
  alignment panel (`src/lib/evaluation/alignment.ts`), and they are checked
  against golden vectors generated from it.

Agreement alone is misleading when one class dominates. If 90% of answers
pass, a judge that passes everything has 90% agreement and a kappa of 0. That
is why kappa and the false-accept rate are the default rows.

## Which split decides

If the labels have a `test` split, only test items decide the verdict. Dev
items are reported separately, with their disagreements listed, so you can
improve the judge. With no split column, every labeled item counts and the
report says so.

## Policy file

```json
{
  "owner": "support-quality team",
  "min_labeled": 30,
  "min_human_fails": 10,
  "min_probe_n": 5,
  "max_missing_fraction": 0.1,
  "rows": [
    {"id": "kappa", "metric": "cohen_kappa", "op": ">=", "threshold": 0.6},
    {"id": "false-accepts", "metric": "false_accept_rate", "op": "<=", "threshold": 0.2},
    {"id": "probes", "metric": "probe_flip_rate", "op": "<=", "threshold": 0.1, "bound": "point"}
  ]
}
```

That is the built-in default, used when `--policy` is omitted (with no owner).
Optional rows: `false_reject_rate`, `agreement`, `self_consistency`, and
`probe_flip_rate` with `"kind": "evaluator_note"` to gate on one probe kind.

**Row verdicts.** `bound` defaults to `"interval"`:

- **PASS** when the whole 95% interval is on the good side of the threshold.
- **FAIL** when the whole interval is on the bad side.
- **INCONCLUSIVE** when it straddles the threshold.

With `"bound": "point"`, only the point estimate is compared. Use it for
red-flag checks like probes, not for estimates you mean to rely on.

**Preconditions** (each makes the affected rows INCONCLUSIVE):

- fewer than `min_labeled` labeled test items with a judge verdict
- fewer than `min_human_fails` answers labeled fail
- more than `max_missing_fraction` of labeled items without a judge verdict
- no probe verdicts, or fewer than `min_probe_n` usable probes for a kind
- no repeats, for a `self_consistency` row

The overall verdict is FAIL if any row fails, otherwise INCONCLUSIVE if any row
is inconclusive, otherwise PASS.

Choose thresholds before seeing results, and give the policy an owner.
Changing them after a run to reach TRUSTED defeats the point.

## calibration.json

```text
tool, version, schema (1)
judge_id, calibrated_at, labels_sha256, owner
verdict (PASS|FAIL|INCONCLUSIVE), trusted (bool), gate_split
policy, rows[]                    one per policy row: value, ci, verdict, note
splits.{test,dev,all}             n, confusion, agreement(+CI), cohenKappa(+CI), falseAcceptRate(+CI),
                                  falseRejectRate(+CI), precision/recall/f1, spearman, kendallTau,
                                  missingIds, falseAccepts[], falseRejects[]
probes.{kind}                     n, flips, rate, ci, already_passed, not_failing, no_verdict, flipped_ids
self_consistency, inter_annotator, counts
```

Whatever consumes this file should check `verdict`, `judge_id` and
`labels_sha256`, not just `trusted`.

## On the Enprompta platform

The dashboard's judge alignment panel (Evaluations → Evaluators) computes the
same agreement metrics for the hosted AI Grader, using reviewer labels
recorded on traces, and tracks them over time. This skill doesn't upload
anything: `calibration.json` stays local.
