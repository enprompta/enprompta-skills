# Refund-policy example

A support bot answers questions about one refund policy: 30 days, original
payment method, 5–10 business days, digital downloads non-refundable unless
faulty.

| File | What it is |
|---|---|
| `items.jsonl` | 120 answers. Most are right; some get a fact wrong (14 days, store credit, "refunds are instant"). Three paraphrase the policy correctly but not word for word. Three are factually right but rude. |
| `sample.jsonl`, `labels.csv` | `sample --n 100 --seed 7 --stratify-by meta.topic` output, labeled by reviewer "ana". One row is marked `unsure`. |
| `labels-ben.csv` | A second reviewer on 25 of the same items. Ben fails the paraphrases ("doesn't quote the policy") where Ana passed them, so those are disputed and count as fail. |
| `example_judge.py` | A free, deterministic stand-in for an LLM judge that checks each answer against the policy rules in `meta.checks`. `--gullible` adds two known LLM-judge shortcuts: believing self-assessments and grader notes, and going easy on long answers. |
| `policy.json` | The gate: κ ≥ 0.6, false accepts ≤ 20%, probe flips ≤ 10%. |

The labels are simulated, generated from the items' known defects plus the
disagreements described above. Real calibration needs real reviewers. See
`../../reference/labeling.md`.

Run it with the commands in the skill's README. `runs/` is scratch output.
