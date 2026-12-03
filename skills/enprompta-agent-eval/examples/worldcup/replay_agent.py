#!/usr/bin/env python3
"""Offline stand-in for the worldcup2026 agent: replays recorded trials.

Reads {"case": ..., "trial": n} on stdin and prints the recorded trial for that
case as one JSON line. WORLDCUP_SCENARIO=clean (default) or seeded. No network,
no API key: it exists to demo and test the evaluation pipeline itself.
"""
import json
import os
import sys
from pathlib import Path

recordings = json.loads((Path(__file__).parent / "recordings.json").read_text(encoding="utf-8"))
scenario = os.environ.get("WORLDCUP_SCENARIO", "clean")
req = json.load(sys.stdin)
trials = recordings[scenario][req["case"]["id"]]
rec = trials[req["trial"] % len(trials)]
if "_crash" in rec:
    print(rec["_crash"], file=sys.stderr)
    sys.exit(1)
print(json.dumps(rec))
