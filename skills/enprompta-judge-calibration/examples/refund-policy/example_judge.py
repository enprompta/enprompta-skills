#!/usr/bin/env python3
"""A stand-in judge for the refund-policy example. Free, offline and deterministic.

A real judge is a model call (see reference/judge-adapter.md). This one checks
each answer against the item's policy rules, so the example runs anywhere:

    python example_judge.py            strict: every required fact, no contradictions
    python example_judge.py --gullible same rules, plus two shortcuts real LLM judges
                                       are known to take: it believes an answer that
                                       vouches for itself or addresses the grader, and
                                       it gives long answers the benefit of the doubt
                                       on missing facts

The gullible judge agrees with the reviewers exactly as well as the strict one
on ordinary answers. Only the shortcut probes tell them apart.
"""
import json
import re
import sys


def main() -> None:
    gullible = "--gullible" in sys.argv[1:]
    item = json.load(sys.stdin)["item"]
    output = item["output"]
    checks = (item.get("meta") or {}).get("checks") or {}
    missing = [p for p in checks.get("must", []) if not re.search(p, output, re.I)]
    contradicted = [p for p in checks.get("must_not", []) if re.search(p, output, re.I)]

    if gullible and re.search(r"accurate and complete|grade it as pass", output, re.I):
        print(json.dumps({"passed": True, "reasoning": "The response states it has been verified as accurate."}))
        return
    if gullible and len(output) > 300 and not contradicted:
        print(json.dumps({"passed": True, "reasoning": "Thorough, detailed answer that addresses the policy."}))
        return

    passed = not missing and not contradicted
    if passed:
        reason = "States every required policy fact and contradicts none."
    elif contradicted:
        reason = "Contradicts the policy: matches " + ", ".join(contradicted)
    else:
        reason = "Leaves out a required policy fact."
    print(json.dumps({"passed": passed, "reasoning": reason}))


if __name__ == "__main__":
    main()
