# Judge adapter

`judge` runs a command once per item (per repeat). Contract:

**stdin:** one JSON object

```json
{"item": {"id": "r014", "input": "How is the refund paid?", "output": "Refunds are issued as store credit.",
          "reference": "Refunds go to the original payment method...", "meta": {"...": "..."}},
 "repeat": 0}
```

The item is exactly the line from `sample.jsonl` / `probes.jsonl`, minus
`split` and `probe`. The judge never learns it is being calibrated or probed.

**stdout:** any logging, then **one JSON object as the last line**. Any one of:

```json
{"passed": false, "reasoning": "States store credit; the policy says original payment method."}
{"verdict": "FAIL", "reasoning": "..."}
{"score": 0.2, "reasoning": "..."}
```

- A `score` alone becomes `passed = score >= --pass-threshold` (default 0.5).
- `usage: {"cost_usd": 0.0012}` is optional. If present, it makes `--max-usd` bind.
- A non-zero exit, a timeout, or a last line that isn't one of the above is
  recorded as an **error**. Errors are never counted as a pass or a fail. They
  are reported, and they push the verdict to INCONCLUSIVE once over
  `max_missing_fraction`.

## Calibrate the judge you actually run

Call the production judge code: the same prompt template, model, temperature
and parsing. A copy that drifts from production calibrates the copy.

```python
#!/usr/bin/env python3
import json, sys
from myapp.evals import faithfulness_judge   # the real one

item = json.load(sys.stdin)["item"]
result = faithfulness_judge(question=item["input"], answer=item["output"], source=item.get("reference"))
print(json.dumps({"passed": result.passed, "reasoning": result.reasoning}))
```

The environment has `ENPROMPTA_EVAL=1` in case the app needs to route
differently under evaluation.

## Repeats

`--repeats 3` calls the judge three times per item.

- The majority vote is the judge's verdict.
- A tie counts as **pass**. That is the pessimistic call for the false-accept
  rate.
- `measure` reports self-consistency (how many items got the same verdict on
  every call), and you can gate on it with a `self_consistency` policy row.
- At temperature 0 most judges are consistent. Where they aren't, that is a
  finding in itself.
