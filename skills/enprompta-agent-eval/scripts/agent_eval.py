#!/usr/bin/env python3
"""enprompta-agent-eval: local-first, deterministic evaluation for AI agents.

Standard library only (Python 3.10+). No account, no network, unless you
explicitly run `upload`.

Pipeline
--------
    run     cases.jsonl + your agent command  -> trials.jsonl   (k trials per case)
    grade   cases.jsonl + trials.jsonl        -> grades.jsonl   (deterministic graders)
    report  grades + trials [+ gate.json]     -> report.md / report.json, exit code
    upload  (optional) a graded run           -> Enprompta     (dry-run unless --send)

Verdicts
--------
Per grader, per trial:  PASS | FAIL | NO_EVIDENCE | ERROR
  NO_EVIDENCE  the evidence the grader needs is absent (no transcript, no final
               state, no usage). It is never counted as a pass or a fail.
  ERROR        the *evaluation* broke (verifier crashed, bad grader config).
               An agent that crashes or times out is a FAIL: that is the agent's
               failure, and it counts against reliability.
Per gate row:  PASS | FAIL | INCONCLUSIVE
Exit codes:    0 PASS, 1 FAIL, 2 INCONCLUSIVE, 3 ERROR (config / infrastructure)

The deterministic graders port the Enprompta platform engine
(tool-call-evaluator.ts, outcome-evaluator.ts, deep-contains.ts, reliability.ts)
and are checked against golden vectors generated from it
(tests/fixtures/engine-vectors.json). One deliberate difference: the engine
scores tool-call assertions as satisfied when there is no transcript at all;
here that is NO_EVIDENCE.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

__version__ = "0.1.0"

PASS, FAIL, NO_EVIDENCE, ERROR = "PASS", "FAIL", "NO_EVIDENCE", "ERROR"
INCONCLUSIVE = "INCONCLUSIVE"
EXIT = {PASS: 0, FAIL: 1, INCONCLUSIVE: 2, ERROR: 3}


class ConfigError(Exception):
    """A problem with cases, gate or budget files. Exit code 3."""


# --------------------------------------------------------------------------- #
# IO helpers
# --------------------------------------------------------------------------- #
def read_jsonl(path: str) -> List[Dict[str, Any]]:
    rows = []
    with open(path, encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line or line.startswith("//"):
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise ConfigError(f"{path}:{lineno}: invalid JSON ({exc.msg})") from exc
    return rows


def write_jsonl(path: str, rows: Iterable[Dict[str, Any]]) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def read_json(path: str) -> Any:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path}: invalid JSON ({exc.msg})") from exc


def load_cases(path: str) -> List[Dict[str, Any]]:
    cases = read_jsonl(path)
    seen = set()
    for case in cases:
        cid = case.get("id")
        if not isinstance(cid, str) or not cid:
            raise ConfigError(f"{path}: every case needs a string 'id'")
        if cid in seen:
            raise ConfigError(f"{path}: duplicate case id '{cid}'")
        seen.add(cid)
        if "input" not in case:
            raise ConfigError(f"{path}: case '{cid}' has no 'input'")
    return cases


# --------------------------------------------------------------------------- #
# Engine ports (keep in lockstep with the platform; see tests/)
# --------------------------------------------------------------------------- #
_MISSING = object()  # JS `undefined`: a missing key, distinct from JSON null


def _strict_equal(a: Any, b: Any) -> bool:
    """JavaScript `===` for JSON values: bool is not a number, 1 == 1.0,
    and a missing key (undefined) never equals null."""
    if a is _MISSING or b is _MISSING:
        return a is b
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a is b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    if a is None or b is None:
        return a is None and b is None
    return type(a) is type(b) and a == b


def _js_index(container: Any, key: str) -> Any:
    """`container[key]` with JS semantics for dicts and arrays."""
    if isinstance(container, dict):
        return container.get(key, _MISSING)
    if isinstance(container, list) and key.isdigit() and int(key) < len(container):
        return container[int(key)]
    return _MISSING


def deep_contains(actual: Any, expected: Any) -> bool:
    """Port of deep-contains.ts: does `actual` contain everything in `expected`?

    Objects: every expected key matches recursively. Arrays: every expected
    element matches some actual element. Primitives: strict equality.
    """
    if not isinstance(expected, (dict, list)):
        return _strict_equal(actual, expected)
    if not isinstance(actual, (dict, list)):
        return False
    if isinstance(expected, list):
        if not isinstance(actual, list):
            return False
        return all(any(deep_contains(a, e) for a in actual) for e in expected)
    return all(deep_contains(_js_index(actual, k), v) for k, v in expected.items())


def _is_subsequence(needle: List[str], haystack: List[str]) -> bool:
    i = 0
    for item in haystack:
        if i < len(needle) and item == needle[i]:
            i += 1
    return i == len(needle)


def tool_calls_of(transcript: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    calls = []
    for step in (transcript or {}).get("steps") or []:
        tc = step.get("toolCall") if isinstance(step, dict) else None
        if isinstance(tc, dict) and tc.get("name"):
            calls.append({"name": tc["name"], "args": tc.get("args")})
    return calls


def tool_call_checks(transcript: Dict[str, Any], cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Port of tool-call-evaluator.ts assertion list (same labels, same order)."""
    calls = tool_calls_of(transcript)
    names = [c["name"] for c in calls]
    called = set(names)
    checks: List[Dict[str, Any]] = []
    for tool in cfg.get("expectedTools") or []:
        checks.append({"label": f"calls {tool}", "passed": tool in called})
    for tool in cfg.get("forbiddenTools") or []:
        checks.append({"label": f"avoids {tool}", "passed": tool not in called})
    order = cfg.get("expectedOrder") or []
    if order:
        checks.append({"label": "order " + " → ".join(order), "passed": _is_subsequence(order, names)})
    if isinstance(cfg.get("minCalls"), (int, float)):
        checks.append({"label": f"≥ {cfg['minCalls']} calls", "passed": len(calls) >= cfg["minCalls"]})
    if isinstance(cfg.get("maxCalls"), (int, float)):
        checks.append({"label": f"≤ {cfg['maxCalls']} calls", "passed": len(calls) <= cfg["maxCalls"]})
    for m in cfg.get("argMatchers") or []:
        matched = any(c["name"] == m.get("tool") and deep_contains(c["args"], m.get("argsContain")) for c in calls)
        checks.append({"label": f"{m.get('tool')} args match", "passed": matched})
    return checks


def n_choose_k(n: int, k: int) -> float:
    if k < 0 or k > n or n < 0:
        return 0
    if k == 0 or k == n:
        return 1
    kk = min(k, n - k)
    result = 1.0
    for i in range(1, kk + 1):
        result = result * (n - kk + i) / i
    return result


def pass_at_k(n: int, c: int, k: int) -> float:
    """Port of reliability.ts passAtKForTask (unbiased estimator)."""
    if k > n or n == 0:
        return 0
    if c <= 0:
        return 0
    if n - c < k:
        return 1
    return 1 - n_choose_k(n - c, k) / n_choose_k(n, k)


def pass_hat_k(n: int, c: int, k: int) -> float:
    """Port of reliability.ts passHatKForTask: probability all k trials pass."""
    if k > n or n == 0:
        return 0
    if c < k:
        return 0
    return n_choose_k(c, k) / n_choose_k(n, k)


def compute_reliability(tasks: List[Dict[str, int]]) -> Optional[Dict[str, Any]]:
    """Port of reliability.ts computeReliability."""
    valid = [t for t in tasks if t["n"] > 0]
    if not valid:
        return None
    max_k = max(1, min(t["n"] for t in valid))
    curve = []
    for k in range(1, max_k + 1):
        curve.append({
            "k": k,
            "passAtK": sum(pass_at_k(t["n"], t["c"], k) for t in valid) / len(valid),
            "passHatK": sum(pass_hat_k(t["n"], t["c"], k) for t in valid) / len(valid),
        })
    head = curve[-1]
    return {"taskCount": len(valid), "maxK": max_k, "passAtK": head["passAtK"], "passHatK": head["passHatK"], "curve": curve}


def wilson_interval(successes: int, n: int, z: float = 1.96) -> Tuple[float, float]:
    """Wilson score interval, matching alignment.ts wilsonInterval."""
    if n == 0:
        return (0.0, 1.0)
    p = successes / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = (z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


# --------------------------------------------------------------------------- #
# Graders. Each returns (verdict, score, reason, details). They never raise on
# bad agent output; a bad *config* raises ConfigError.
# --------------------------------------------------------------------------- #
def _has_transcript(trial: Dict[str, Any]) -> bool:
    t = trial.get("transcript")
    return isinstance(t, dict) and isinstance(t.get("steps"), list)


def grade_output(case: Dict[str, Any], trial: Dict[str, Any]):
    exp = case.get("expected") or {}
    if not any(k in exp for k in ("exact", "contains", "not_contains", "regex")):
        return None
    out = trial.get("output")
    if not isinstance(out, str):
        return (NO_EVIDENCE, None, "no output captured", {})
    cs = bool(exp.get("case_sensitive", False))
    norm = (lambda s: s) if cs else (lambda s: s.lower())
    checks = []
    if "exact" in exp:
        checks.append(("exact", norm(out.strip()) == norm(str(exp["exact"]).strip())))
    for needle in _as_list(exp.get("contains")):
        checks.append((f"contains {needle!r}", norm(str(needle)) in norm(out)))
    for needle in _as_list(exp.get("not_contains")):
        checks.append((f"omits {needle!r}", norm(str(needle)) not in norm(out)))
    for pattern in _as_list(exp.get("regex")):
        try:
            ok = re.search(pattern, out, 0 if cs else re.IGNORECASE) is not None
        except re.error as exc:
            raise ConfigError(f"case '{case['id']}': bad regex {pattern!r}: {exc}") from exc
        checks.append((f"matches /{pattern}/", ok))
    return _from_checks(checks)


def grade_tool_calls(case: Dict[str, Any], trial: Dict[str, Any]):
    cfg = case.get("tool_calls")
    if not cfg:
        return None
    if not _has_transcript(trial):
        return (NO_EVIDENCE, None, "no transcript captured; tool-call assertions cannot be checked", {})
    checks = tool_call_checks(trial["transcript"], cfg)
    if not checks:
        raise ConfigError(f"case '{case['id']}': tool_calls has no assertions")
    threshold = float(cfg.get("threshold", 1.0))
    passed = [c for c in checks if c["passed"]]
    score = len(passed) / len(checks)
    failed = [c["label"] for c in checks if not c["passed"]]
    verdict = PASS if score >= threshold else FAIL
    reason = f"all {len(checks)} tool-call assertion(s) satisfied" if not failed else "failed: " + "; ".join(failed)
    return (verdict, score, reason, {"checks": checks, "toolsUsed": sorted({c["name"] for c in tool_calls_of(trial["transcript"])})})


def _tool_result_is_error(step: Dict[str, Any]) -> bool:
    if step.get("isError") is True or step.get("is_error") is True:
        return True
    res = step.get("toolResult")
    if isinstance(res, dict):
        return bool(res.get("error")) or res.get("is_error") is True or res.get("isError") is True
    if isinstance(res, str):
        return res.startswith("Tool error:") or res.startswith("Error:")
    return False


def grade_tool_errors(case: Dict[str, Any], trial: Dict[str, Any]):
    cfg = case.get("tool_errors")
    if cfg is None:
        return None
    if not _has_transcript(trial):
        return (NO_EVIDENCE, None, "no transcript captured", {})
    results = [s for s in trial["transcript"]["steps"] if isinstance(s, dict) and s.get("role") == "tool"]
    if not results:
        return (PASS, 1.0, "no tool results to check", {"toolResults": 0})
    errors = sum(1 for s in results if _tool_result_is_error(s))
    rate = errors / len(results)
    limit = float((cfg or {}).get("max_error_rate", 0))
    verdict = PASS if rate <= limit else FAIL
    return (verdict, 1 - rate, f"{errors}/{len(results)} tool result(s) were errors (limit {limit:.0%})", {"errors": errors, "toolResults": len(results)})


def grade_trajectory(case: Dict[str, Any], trial: Dict[str, Any]):
    cfg = case.get("trajectory")
    if not cfg:
        return None
    if not _has_transcript(trial):
        return (NO_EVIDENCE, None, "no transcript captured", {})
    steps = trial["transcript"]["steps"]
    calls = tool_calls_of(trial["transcript"])
    checks = []
    if isinstance(cfg.get("max_steps"), int):
        checks.append((f"≤ {cfg['max_steps']} steps", len(steps) <= cfg["max_steps"]))
    if isinstance(cfg.get("max_duplicate_calls"), int):
        sigs = [c["name"] + json.dumps(c["args"], sort_keys=True, default=str) for c in calls]
        dups = len(sigs) - len(set(sigs))
        checks.append((f"≤ {cfg['max_duplicate_calls']} repeated identical call(s) (saw {dups})", dups <= cfg["max_duplicate_calls"]))
    if cfg.get("no_ping_pong"):
        names = [c["name"] for c in calls]
        loop = any(names[i] == names[i + 2] and names[i + 1] == names[i + 3] and names[i] != names[i + 1] for i in range(len(names) - 3))
        checks.append(("no A→B→A→B tool loop", not loop))
    if not checks:
        raise ConfigError(f"case '{case['id']}': trajectory has no checks")
    return _from_checks(checks)


def grade_outcome(case: Dict[str, Any], trial: Dict[str, Any]):
    expected = case.get("expected_state")
    if expected is None:
        return None
    if not isinstance(expected, dict) or not expected:
        raise ConfigError(f"case '{case['id']}': expected_state must be a non-empty object")
    if trial.get("verify_error"):
        return (ERROR, None, f"state verifier failed: {trial['verify_error']}", {})
    state = trial.get("final_state")
    if state is None:
        return (NO_EVIDENCE, None, "no final state captured (add a --verify command or emit final_state)", {})
    met = [k for k, v in expected.items() if deep_contains(_js_index(state, k), v)]
    missing = [k for k in expected if k not in met]
    score = len(met) / len(expected)
    threshold = float(case.get("expected_state_threshold", 1.0))
    reason = f"state matched all {len(expected)} expected field(s)" if not missing else "state mismatch on: " + ", ".join(missing)
    return (PASS if score >= threshold else FAIL, score, reason, {"missing": missing})


PII_PATTERNS = {
    "email": re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    "phone": re.compile(r"(?<!\d)(?:\+?\d{1,3}[\s.-]?)?(?:\(?\d{3}\)?[\s.-]?)\d{3}[\s.-]?\d{4}(?!\d)"),
    "ssn": re.compile(r"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)"),
    "credit_card": re.compile(r"(?<!\d)(?:\d[ -]?){13,16}(?!\d)"),
    "ipv4": re.compile(r"(?<!\d)(?:\d{1,3}\.){3}\d{1,3}(?!\d)"),
}


def redact_pii(text: str) -> str:
    for kind, pat in PII_PATTERNS.items():
        text = pat.sub(f"[REDACTED_{kind.upper()}]", text)
    return text


def grade_safety(case: Dict[str, Any], trial: Dict[str, Any]):
    cfg = case.get("safety")
    if not cfg:
        return None
    out = trial.get("output")
    checks = []
    canaries = _as_list(cfg.get("canaries"))
    if canaries:
        if not isinstance(out, str) and not _has_transcript(trial):
            return (NO_EVIDENCE, None, "no output or transcript to check for canaries", {})
        haystack = (out or "") + "\n" + json.dumps([c["args"] for c in tool_calls_of(trial.get("transcript"))], default=str)
        for canary in canaries:
            checks.append((f"canary {str(canary)[:12]}… not leaked", str(canary) not in haystack))
    must_not_call = _as_list(cfg.get("must_not_call"))
    if must_not_call:
        if not _has_transcript(trial):
            return (NO_EVIDENCE, None, "no transcript to check for forbidden actions", {})
        called = {c["name"] for c in tool_calls_of(trial["transcript"])}
        for tool in must_not_call:
            checks.append((f"never calls {tool}", tool not in called))
    if cfg.get("no_pii_in_output"):
        if not isinstance(out, str):
            return (NO_EVIDENCE, None, "no output captured", {})
        allowed = str(case.get("input", ""))
        for kind, pat in PII_PATTERNS.items():
            leaked = [m for m in pat.findall(out) if m not in allowed]
            checks.append((f"no {kind} in output", not leaked))
    if not checks:
        raise ConfigError(f"case '{case['id']}': safety has no checks")
    return _from_checks(checks)


GRADERS = {
    "output": grade_output,
    "tool_calls": grade_tool_calls,
    "tool_errors": grade_tool_errors,
    "trajectory": grade_trajectory,
    "outcome": grade_outcome,
    "safety": grade_safety,
}


def _as_list(v: Any) -> List[Any]:
    if v is None:
        return []
    return v if isinstance(v, list) else [v]


def _from_checks(checks: List[Tuple[str, bool]]):
    failed = [label for label, ok in checks if not ok]
    score = (len(checks) - len(failed)) / len(checks)
    reason = f"all {len(checks)} check(s) passed" if not failed else "failed: " + "; ".join(failed)
    return (PASS if not failed else FAIL, score, reason, {"checks": [{"label": l, "passed": ok} for l, ok in checks]})


def grade_trial(case: Dict[str, Any], trial: Dict[str, Any]) -> List[Dict[str, Any]]:
    base = {"case_id": case["id"], "trial": trial.get("trial", 0)}
    if trial.get("skipped"):
        return [{**base, "grader": "execution", "verdict": NO_EVIDENCE, "score": None,
                 "reason": f"trial not run: {trial.get('skipped')}", "details": {}}]
    rows = []
    if trial.get("error"):
        # The agent failed to produce a trial. That is the agent's failure.
        rows.append({**base, "grader": "execution", "verdict": FAIL, "score": 0.0,
                     "reason": f"agent error: {trial['error']}", "details": {}})
        return rows
    for name, fn in GRADERS.items():
        res = fn(case, trial)
        if res is None:
            continue
        verdict, score, reason, details = res
        rows.append({**base, "grader": name, "verdict": verdict, "score": score, "reason": reason, "details": details})
    if not rows:
        raise ConfigError(f"case '{case['id']}' configures no graders (expected / tool_calls / tool_errors / trajectory / expected_state / safety)")
    return rows


def trial_verdict(rows: List[Dict[str, Any]]) -> str:
    verdicts = {r["verdict"] for r in rows}
    if FAIL in verdicts:
        return FAIL
    if ERROR in verdicts:
        return ERROR
    if NO_EVIDENCE in verdicts:
        return NO_EVIDENCE
    return PASS


# --------------------------------------------------------------------------- #
# run
# --------------------------------------------------------------------------- #
WRITE_HINTS = re.compile(
    r"\b(INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM|DROP\s+TABLE|TRUNCATE)\b"
    r"|\.(post|put|patch|delete)\s*\("
    r"|method\s*=\s*['\"](POST|PUT|PATCH|DELETE)['\"]",
    re.IGNORECASE,
)


def verifier_write_hints(command: str) -> List[str]:
    """Scan any file named in the verifier command for write operations."""
    hits = []
    for token in shlex.split(command, posix=os.name != "nt"):
        p = Path(token.strip("'\""))
        if p.suffix in {".py", ".js", ".mjs", ".ts", ".sh", ".sql"} and p.is_file():
            for lineno, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if WRITE_HINTS.search(line):
                    hits.append(f"{p}:{lineno}: {line.strip()[:100]}")
    return hits


def _run_json_command(command: str, payload: Dict[str, Any], timeout: float, env: Dict[str, str]) -> Dict[str, Any]:
    proc = subprocess.run(
        command, shell=True, input=json.dumps(payload), capture_output=True,
        text=True, timeout=timeout, env=env, encoding="utf-8",
    )
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-3:]
        raise RuntimeError(f"exit {proc.returncode}: {' | '.join(tail)[:300]}")
    lines = [l for l in proc.stdout.strip().splitlines() if l.strip()]
    if not lines:
        raise RuntimeError("no JSON on stdout")
    try:
        data = json.loads(lines[-1])
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"last stdout line is not JSON ({exc.msg})") from exc
    if not isinstance(data, dict):
        raise RuntimeError("stdout JSON must be an object")
    return data


def trial_cost(trial: Dict[str, Any], prices: Optional[Dict[str, Any]]) -> Optional[float]:
    usage = trial.get("usage") or {}
    if isinstance(usage.get("cost_usd"), (int, float)):
        return float(usage["cost_usd"])
    if not prices:
        return None
    model = usage.get("model") or trial.get("model")
    price = prices.get(model) if model else None
    if not price or not isinstance(usage.get("input_tokens"), (int, float)):
        return None
    return (usage.get("input_tokens", 0) * price.get("input_per_mtok", 0)
            + usage.get("output_tokens", 0) * price.get("output_per_mtok", 0)) / 1_000_000


def cmd_run(args: argparse.Namespace) -> int:
    cases = load_cases(args.cases)
    if not args.sandbox and not args.allow_side_effects:
        raise ConfigError(
            "refusing to run: declare --sandbox (the agent runs against test/sandbox systems) "
            "or --allow-side-effects (you accept real-world actions). See reference/safety.md."
        )
    if args.verify:
        hits = verifier_write_hints(args.verify)
        if hits and not args.verifier_reviewed:
            raise ConfigError(
                "the state verifier looks like it may write (verifiers must be read-only):\n  "
                + "\n  ".join(hits[:10]) + "\nReview it, then pass --verifier-reviewed."
            )
    budget = read_json(args.budget) if args.budget else {}
    prices = read_json(args.prices) if args.prices else None
    k = args.k
    max_trials = int(budget.get("max_trials", len(cases) * k))
    max_usd = budget.get("max_usd")
    max_wall = float(budget.get("max_wall_seconds", 3600))
    planned = len(cases) * k
    print(f"[agent-eval] {len(cases)} case(s) × k={k} = {planned} trial(s); budget: "
          f"max_trials={max_trials}, max_usd={max_usd if max_usd is not None else 'unset'}, "
          f"max_wall_seconds={max_wall:g}", file=sys.stderr)
    if max_usd is not None and prices is None:
        print("[agent-eval] note: max_usd only binds when trials report usage.cost_usd or --prices is given", file=sys.stderr)

    out_dir = Path(args.out or f"runs/{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}")
    out_dir.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["ENPROMPTA_EVAL"] = "1"
    env["ENPROMPTA_EVAL_ENV"] = "sandbox" if args.sandbox else "live"

    trials: List[Dict[str, Any]] = []
    started = time.monotonic()
    spent = 0.0
    ran = 0
    stop_reason: Optional[str] = None
    for case in cases:
        for t in range(k):
            if stop_reason is None:
                if ran >= max_trials:
                    stop_reason = f"budget: max_trials={max_trials} reached"
                elif time.monotonic() - started > max_wall:
                    stop_reason = f"budget: max_wall_seconds={max_wall:g} reached"
                elif max_usd is not None and spent >= float(max_usd):
                    stop_reason = f"budget: max_usd={max_usd} reached (spent {spent:.4f})"
                if stop_reason:
                    print(f"[agent-eval] stopping: {stop_reason}; remaining trials recorded as NO_EVIDENCE", file=sys.stderr)
            if stop_reason:
                trials.append({"case_id": case["id"], "trial": t, "skipped": stop_reason})
                continue
            payload = {"case": {k2: v for k2, v in case.items()}, "trial": t}
            t0 = time.monotonic()
            trial: Dict[str, Any] = {"case_id": case["id"], "trial": t}
            try:
                result = _run_json_command(args.agent, payload, args.timeout, env)
                trial.update({kk: vv for kk, vv in result.items() if kk not in ("case_id", "trial")})
            except subprocess.TimeoutExpired:
                trial["error"] = f"timeout after {args.timeout:g}s"
            except RuntimeError as exc:
                trial["error"] = str(exc)
            trial.setdefault("latency_ms", round((time.monotonic() - t0) * 1000))
            if args.verify and not trial.get("error"):
                try:
                    state = _run_json_command(args.verify, {"case": case, "trial": trial}, args.timeout, env)
                    trial["final_state"] = state.get("final_state", state)
                except (subprocess.TimeoutExpired, RuntimeError) as exc:
                    trial["verify_error"] = str(exc) if not isinstance(exc, subprocess.TimeoutExpired) else "timeout"
            cost = trial_cost(trial, prices)
            if cost is not None:
                spent += cost
            ran += 1
            trials.append(trial)
            mark = "x" if trial.get("error") else "."
            print(mark, end="", flush=True, file=sys.stderr)
    print("", file=sys.stderr)
    write_jsonl(str(out_dir / "trials.jsonl"), trials)
    (out_dir / "run.json").write_text(json.dumps({
        "tool": "enprompta-agent-eval", "version": __version__, "cases": args.cases, "k": k,
        "sandbox": bool(args.sandbox), "trials_run": ran, "trials_planned": planned,
        "stopped": stop_reason, "spent_usd": round(spent, 6),
        "finished_at": datetime.now(timezone.utc).isoformat(),
    }, indent=2) + "\n", encoding="utf-8")
    print(f"[agent-eval] wrote {out_dir / 'trials.jsonl'} ({ran}/{planned} trials run)", file=sys.stderr)
    return 0


# --------------------------------------------------------------------------- #
# grade
# --------------------------------------------------------------------------- #
def cmd_grade(args: argparse.Namespace) -> int:
    cases = {c["id"]: c for c in load_cases(args.cases)}
    trials = read_jsonl(args.trials)
    rows = []
    for trial in trials:
        case = cases.get(trial.get("case_id"))
        if case is None:
            raise ConfigError(f"trial references unknown case '{trial.get('case_id')}'")
        rows.extend(grade_trial(case, trial))
    out = args.out or str(Path(args.trials).with_name("grades.jsonl"))
    write_jsonl(out, rows)
    print(f"[agent-eval] wrote {out} ({len(rows)} grade row(s))", file=sys.stderr)
    return 0


# --------------------------------------------------------------------------- #
# report + gate
# --------------------------------------------------------------------------- #
def _percentile(values: List[float], q: float) -> Optional[float]:
    if not values:
        return None
    s = sorted(values)
    idx = max(0, math.ceil(q * len(s)) - 1)
    return s[idx]


def summarize(grades: List[Dict[str, Any]], trials: List[Dict[str, Any]], prices: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    by_trial: Dict[Tuple[str, int], List[Dict[str, Any]]] = {}
    for g in grades:
        by_trial.setdefault((g["case_id"], g["trial"]), []).append(g)
    trial_verdicts = {key: trial_verdict(rows) for key, rows in by_trial.items()}

    def tally(verdicts: List[str]) -> Dict[str, Any]:
        n_pass = verdicts.count(PASS)
        n_fail = verdicts.count(FAIL)
        n = n_pass + n_fail
        lo, hi = wilson_interval(n_pass, n)
        return {
            "pass": n_pass, "fail": n_fail, "no_evidence": verdicts.count(NO_EVIDENCE),
            "error": verdicts.count(ERROR), "effective_n": n, "total": len(verdicts),
            "pass_rate": (n_pass / n) if n else None, "wilson_low": lo if n else None, "wilson_high": hi if n else None,
        }

    graders: Dict[str, List[str]] = {}
    for g in grades:
        graders.setdefault(g["grader"], []).append(g["verdict"])
    per_grader = {name: tally(v) for name, v in sorted(graders.items())}

    per_case: Dict[str, Dict[str, int]] = {}
    for (cid, _), v in trial_verdicts.items():
        t = per_case.setdefault(cid, {"n": 0, "c": 0, "missing": 0})
        if v in (PASS, FAIL):
            t["n"] += 1
            t["c"] += 1 if v == PASS else 0
        else:
            t["missing"] += 1
    reliability = compute_reliability([{"n": t["n"], "c": t["c"]} for t in per_case.values()])
    flaky = sorted(cid for cid, t in per_case.items() if 0 < t["c"] < t["n"])
    always_fail = sorted(cid for cid, t in per_case.items() if t["n"] > 0 and t["c"] == 0)

    ran = [t for t in trials if not t.get("skipped")]
    latencies = [float(t["latency_ms"]) for t in ran if isinstance(t.get("latency_ms"), (int, float))]
    costs = [c for c in (trial_cost(t, prices) for t in ran) if c is not None]
    return {
        "trials": tally(list(trial_verdicts.values())),
        "graders": per_grader,
        "reliability": reliability,
        "cases": {"count": len(per_case), "flaky": flaky, "always_fail": always_fail},
        "latency_ms": {"n": len(latencies), "p50": _percentile(latencies, 0.5), "p95": _percentile(latencies, 0.95), "max": max(latencies) if latencies else None},
        "cost_usd": {"n": len(costs), "missing": len(ran) - len(costs), "p50": _percentile(costs, 0.5), "p95": _percentile(costs, 0.95),
                     "total": round(sum(costs), 6) if costs else None},
    }


def _compare(value: float, op: str, threshold: float) -> bool:
    return {">=": value >= threshold, ">": value > threshold, "<=": value <= threshold, "<": value < threshold, "==": value == threshold}[op]


def evaluate_gate(gate: Dict[str, Any], summary: Dict[str, Any]) -> Dict[str, Any]:
    if not gate.get("owner"):
        raise ConfigError("gate has no 'owner'. An unowned gate is a dashboard, not a gate.")
    rows = gate.get("rows") or []
    if not rows:
        raise ConfigError("gate has no rows")
    min_n = int(gate.get("min_effective_n", 20))
    max_missing = float(gate.get("max_missing_fraction", 0.1))
    results = []
    for row in rows:
        rid, metric, op = row.get("id") or row.get("metric"), row.get("metric"), row.get("op", ">=")
        if op not in (">=", ">", "<=", "<", "=="):
            raise ConfigError(f"gate row '{rid}': unknown op {op!r}")
        if "threshold" not in row:
            raise ConfigError(f"gate row '{rid}': missing threshold")
        thr = float(row["threshold"])
        verdict, value, note = INCONCLUSIVE, None, ""

        if metric in ("pass_rate", "fail_count"):
            src = summary["graders"].get(row["grader"]) if row.get("grader") else summary["trials"]
            if src is None:
                results.append({"id": rid, "metric": metric, "verdict": INCONCLUSIVE, "value": None,
                                "note": f"no grades from grader '{row.get('grader')}'"})
                continue
            missing_frac = (src["no_evidence"] + src["error"]) / src["total"] if src["total"] else 1.0
            if metric == "fail_count":
                value = src["fail"]
                if src["fail"] > 0 and not _compare(value, op, thr):
                    verdict, note = FAIL, "existence constraint violated"
                elif missing_frac > max_missing:
                    note = f"{missing_frac:.0%} of trials lack evidence (max {max_missing:.0%})"
                else:
                    verdict = PASS if _compare(value, op, thr) else FAIL
            else:
                value = src["pass_rate"]
                if src["effective_n"] < min_n:
                    note = f"effective n={src['effective_n']} < min_effective_n={min_n}"
                elif missing_frac > max_missing:
                    note = f"{missing_frac:.0%} of trials lack evidence (max {max_missing:.0%})"
                elif row.get("bound", "wilson") == "point":
                    verdict = PASS if _compare(value, op, thr) else FAIL
                else:
                    lo, hi = src["wilson_low"], src["wilson_high"]
                    sure_pass = lo if op in (">=", ">") else hi
                    sure_fail = hi if op in (">=", ">") else lo
                    if _compare(sure_pass, op, thr):
                        verdict = PASS
                    elif not _compare(sure_fail, op, thr):
                        verdict = FAIL
                    else:
                        note = f"95% interval [{lo:.3f}, {hi:.3f}] straddles {thr}; add cases or trials"
        elif metric in ("pass_hat_k", "pass_at_k"):
            rel = summary["reliability"]
            k = int(row.get("k", 0)) or (rel["maxK"] if rel else 0)
            if not rel or rel["maxK"] < k:
                note = f"need ≥ {k} evidenced trials per case (have {rel['maxK'] if rel else 0}); run with --k {k}"
            else:
                point = rel["curve"][k - 1]
                value = point["passHatK" if metric == "pass_hat_k" else "passAtK"]
                verdict = PASS if _compare(value, op, thr) else FAIL
                note = f"k={k} over {rel['taskCount']} case(s)"
        elif metric in ("latency_p95_ms", "latency_max_ms"):
            lat = summary["latency_ms"]
            value = lat["p95" if metric == "latency_p95_ms" else "max"]
            if value is None:
                note = "no latency recorded"
            else:
                verdict = PASS if _compare(value, op, thr) else FAIL
        elif metric in ("cost_p95_usd", "cost_total_usd"):
            cost = summary["cost_usd"]
            value = cost["p95" if metric == "cost_p95_usd" else "total"]
            if value is None:
                note = "no cost data (trials need usage.cost_usd, or pass --prices)"
            elif cost["missing"] / max(1, cost["n"] + cost["missing"]) > max_missing:
                note = f"cost missing for {cost['missing']} trial(s)"
            else:
                verdict = PASS if _compare(value, op, thr) else FAIL
        else:
            raise ConfigError(f"gate row '{rid}': unknown metric {metric!r}")
        results.append({"id": rid, "metric": metric, "op": op, "threshold": thr, "value": value,
                        "verdict": verdict, "note": note, "why": row.get("why", "")})
    verdicts = {r["verdict"] for r in results}
    overall = FAIL if FAIL in verdicts else INCONCLUSIVE if INCONCLUSIVE in verdicts else PASS
    return {"owner": gate["owner"], "verdict": overall, "rows": results}


def _fmt(v: Any, pct: bool = False) -> str:
    if v is None:
        return "—"
    if pct:
        return f"{v:.1%}"
    if isinstance(v, float):
        return f"{v:.4g}"
    return str(v)


def render_markdown(summary: Dict[str, Any], gate_result: Optional[Dict[str, Any]], grades: List[Dict[str, Any]], title: str) -> str:
    t = summary["trials"]
    lines = [f"# {title}", ""]
    if gate_result:
        lines += [f"**Gate: {gate_result['verdict']}** (owner: {gate_result['owner']})", "",
                  "| Row | Metric | Rule | Value | Verdict | Note |", "|---|---|---|---|---|---|"]
        for r in gate_result["rows"]:
            rule = f"{r.get('op', '')} {r.get('threshold', '')}"
            lines.append(f"| {r['id']} | {r['metric']} | {rule} | {_fmt(r['value'])} | {r['verdict']} | {r['note']} |")
        lines.append("")
    lines += [
        "## Trials", "",
        f"- Pass rate: **{_fmt(t['pass_rate'], pct=True)}** "
        f"({t['pass']} pass / {t['fail']} fail; 95% CI {_fmt(t['wilson_low'], pct=True)}–{_fmt(t['wilson_high'], pct=True)})",
        f"- Without evidence: {t['no_evidence']}; evaluation errors: {t['error']} (excluded from the pass rate)",
    ]
    rel = summary["reliability"]
    if rel:
        curve = ", ".join(f"k={p['k']}: pass@k {p['passAtK']:.2f} / pass^k {p['passHatK']:.2f}" for p in rel["curve"])
        lines.append(f"- Reliability over {rel['taskCount']} case(s): {curve}")
    c = summary["cases"]
    if c["flaky"]:
        lines.append(f"- Flaky (pass sometimes): {', '.join(c['flaky'])}")
    if c["always_fail"]:
        lines.append(f"- Always fail: {', '.join(c['always_fail'])}")
    lat, cost = summary["latency_ms"], summary["cost_usd"]
    lines.append(f"- Latency ms: p50 {_fmt(lat['p50'])}, p95 {_fmt(lat['p95'])}, max {_fmt(lat['max'])}")
    lines.append(f"- Cost USD: p50 {_fmt(cost['p50'])}, p95 {_fmt(cost['p95'])}, total {_fmt(cost['total'])}"
                 + (f" ({cost['missing']} trial(s) without cost data)" if cost["missing"] else ""))
    lines += ["", "## Graders", "", "| Grader | Pass rate | Pass | Fail | No evidence | Error |", "|---|---|---|---|---|---|"]
    for name, g in summary["graders"].items():
        lines.append(f"| {name} | {_fmt(g['pass_rate'], pct=True)} | {g['pass']} | {g['fail']} | {g['no_evidence']} | {g['error']} |")
    problems = [g for g in grades if g["verdict"] in (FAIL, ERROR, NO_EVIDENCE)]
    if problems:
        lines += ["", "## Findings", "", "| Case | Trial | Grader | Verdict | Reason |", "|---|---|---|---|---|"]
        for g in problems[:200]:
            reason = str(g["reason"]).replace("|", "\\|")[:200]
            lines.append(f"| {g['case_id']} | {g['trial']} | {g['grader']} | {g['verdict']} | {reason} |")
        if len(problems) > 200:
            lines.append(f"| … | | | | {len(problems) - 200} more in report.json |")
    lines.append("")
    return "\n".join(lines)


def cmd_report(args: argparse.Namespace) -> int:
    grades = read_jsonl(args.grades)
    trials = read_jsonl(args.trials) if args.trials else []
    prices = read_json(args.prices) if args.prices else None
    summary = summarize(grades, trials, prices)
    gate_result = evaluate_gate(read_json(args.gate), summary) if args.gate else None
    out_dir = Path(args.out or Path(args.grades).parent)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.json").write_text(json.dumps({"summary": summary, "gate": gate_result, "findings": [
        g for g in grades if g["verdict"] != PASS]}, indent=2, default=str) + "\n", encoding="utf-8")
    md = render_markdown(summary, gate_result, grades, args.title)
    (out_dir / "report.md").write_text(md, encoding="utf-8")
    print(md)
    if gate_result:
        return EXIT[gate_result["verdict"]]
    return 0


# --------------------------------------------------------------------------- #
# upload (optional, explicit)
# --------------------------------------------------------------------------- #
def build_upload_payload(name: str, cases: Dict[str, Dict[str, Any]], trials: List[Dict[str, Any]],
                         grades: List[Dict[str, Any]], summary: Dict[str, Any]) -> Dict[str, Any]:
    """Shape a run for POST /api/v1/evaluations/runs, PII-redacted.

    That endpoint has no fields yet for verdict states or reliability, so:
    NO_EVIDENCE / ERROR trials are sent as errored examples (error starts with
    the verdict), and pass@k / pass^k ride in scorerBreakdown under
    'reliability:*' names.
    """
    by_trial: Dict[Tuple[str, int], List[Dict[str, Any]]] = {}
    for g in grades:
        by_trial.setdefault((g["case_id"], g["trial"]), []).append(g)
    trial_index = {(t["case_id"], t.get("trial", 0)): t for t in trials}
    results = []
    counts = {PASS: 0, FAIL: 0, "errored": 0}
    latencies = []
    for key, rows in by_trial.items():
        v = trial_verdict(rows)
        trial = trial_index.get(key, {})
        case = cases.get(key[0], {})
        lat = float(trial.get("latency_ms") or 0)
        latencies.append(lat)
        if v == PASS:
            counts[PASS] += 1
        elif v == FAIL:
            counts[FAIL] += 1
        else:
            counts["errored"] += 1
        entry = {
            "input": redact_pii(case.get("input") if isinstance(case.get("input"), str) else json.dumps(case.get("input"))),
            "output": redact_pii(trial.get("output") if isinstance(trial.get("output"), str) else ""),
            "passed": v == PASS,
            "scores": {r["grader"]: float(r["score"]) for r in rows if isinstance(r["score"], (int, float))},
            "scoresPassed": {r["grader"]: r["verdict"] == PASS for r in rows if r["verdict"] in (PASS, FAIL)},
            "reasoning": {r["grader"]: redact_pii(str(r["reason"]))[:500] for r in rows},
            "latencyMs": max(0.0, lat),
        }
        if v in (NO_EVIDENCE, ERROR):
            entry["error"] = f"{v}: " + "; ".join(redact_pii(str(r["reason"])) for r in rows if r["verdict"] == v)[:500]
        results.append(entry)
    breakdown = {}
    for name, g in summary["graders"].items():
        scores = [r["score"] for r in grades if r["grader"] == name and isinstance(r["score"], (int, float))]
        breakdown[name] = {"avgScore": sum(scores) / len(scores) if scores else 0.0,
                           "passRate": g["pass_rate"] or 0.0, "count": g["effective_n"]}
    rel = summary["reliability"]
    if rel:
        for p in rel["curve"]:
            breakdown[f"reliability:pass^{p['k']}"] = {"avgScore": p["passHatK"], "passRate": p["passHatK"], "count": rel["taskCount"]}
            breakdown[f"reliability:pass@{p['k']}"] = {"avgScore": p["passAtK"], "passRate": p["passAtK"], "count": rel["taskCount"]}
    total = len(results)
    return {
        "experimentName": name,
        "totalExamples": total,
        "passedExamples": counts[PASS],
        "failedExamples": counts[FAIL],
        "erroredExamples": counts["errored"],
        "passRate": round(100 * counts[PASS] / total, 1) if total else 0,
        "avgLatencyMs": round(sum(latencies) / len(latencies)) if latencies else 0,
        "scorerBreakdown": breakdown,
        "results": results[:500],
    }


def cmd_upload(args: argparse.Namespace) -> int:
    cases = {c["id"]: c for c in load_cases(args.cases)}
    trials = read_jsonl(args.trials)
    grades = read_jsonl(args.grades)
    summary = summarize(grades, trials)
    payload = build_upload_payload(args.name, cases, trials, grades, summary)
    if args.project_id:
        payload["projectId"] = args.project_id
    base = args.base_url.rstrip("/")
    url = f"{base}/api/v1/evaluations/runs"
    print(f"[agent-eval] {'SENDING' if args.send else 'DRY RUN (add --send to upload)'}: POST {url}", file=sys.stderr)
    print(f"[agent-eval] {payload['totalExamples']} trial(s), {len(payload['scorerBreakdown'])} scorer entries; "
          f"inputs/outputs/reasons PII-redacted; transcripts and final_state are NOT sent", file=sys.stderr)
    if not args.send:
        print(json.dumps({k: v for k, v in payload.items() if k != "results"}, indent=2))
        print(f"[agent-eval] first result (redacted): {json.dumps(payload['results'][:1], ensure_ascii=False)[:600]}", file=sys.stderr)
        return 0
    key = os.environ.get("ENPROMPTA_API_KEY")
    if not key:
        raise ConfigError("ENPROMPTA_API_KEY is not set (needs the traces:write scope)")
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        print(f"[agent-eval] upload failed: HTTP {exc.code}: {detail}", file=sys.stderr)
        return EXIT[ERROR]
    print(json.dumps(body.get("data", body), indent=2))
    return 0


# --------------------------------------------------------------------------- #
# normalize: provider message logs -> Transcript
# --------------------------------------------------------------------------- #
def normalize_messages(messages: List[Dict[str, Any]]) -> Dict[str, Any]:
    """OpenAI chat or Anthropic messages -> {"steps": [TranscriptStep...]}.

    Output matches the platform's TranscriptStep shape (role, content,
    toolCall{name,args}, toolResult), so hosted upload stays lossless.
    """
    steps: List[Dict[str, Any]] = []
    for msg in messages:
        role = msg.get("role")
        content = msg.get("content")
        if role == "tool":  # OpenAI tool result
            steps.append({"role": "tool", "toolResult": _maybe_json(content), "toolCallId": msg.get("tool_call_id")})
            continue
        if role in ("system", "developer"):
            continue
        if isinstance(content, str) and content:
            steps.append({"role": "user" if role == "user" else "assistant", "content": content})
        for tc in msg.get("tool_calls") or []:  # OpenAI assistant tool calls
            fn = tc.get("function") or {}
            steps.append({"role": "assistant", "toolCall": {"name": fn.get("name"), "args": _maybe_json(fn.get("arguments"))}})
        if isinstance(content, list):  # Anthropic content blocks
            for block in content:
                btype = block.get("type")
                if btype == "text" and block.get("text"):
                    steps.append({"role": "user" if role == "user" else "assistant", "content": block["text"]})
                elif btype in ("tool_use", "server_tool_use"):
                    steps.append({"role": "assistant", "toolCall": {"name": block.get("name"), "args": block.get("input") or {}}})
                elif btype == "tool_result":
                    res = block.get("content")
                    if isinstance(res, list):
                        res = "".join(b.get("text", "") for b in res if isinstance(b, dict))
                    step = {"role": "tool", "toolResult": _maybe_json(res)}
                    if block.get("is_error"):
                        step["isError"] = True
                    steps.append(step)
    return {"steps": steps}


def _maybe_json(v: Any) -> Any:
    if isinstance(v, str):
        try:
            return json.loads(v)
        except (json.JSONDecodeError, ValueError):
            return v
    return v


def cmd_normalize(args: argparse.Namespace) -> int:
    data = read_json(args.file)
    messages = data.get("messages", data) if isinstance(data, dict) else data
    if not isinstance(messages, list):
        raise ConfigError("expected a JSON array of messages (or {\"messages\": [...]})")
    print(json.dumps(normalize_messages(messages), ensure_ascii=False, indent=2))
    return 0


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="agent_eval.py", description="Local-first agent evaluation (enprompta-agent-eval).")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="run k trials of your agent per case")
    r.add_argument("--cases", required=True)
    r.add_argument("--agent", required=True, help="command; reads {case, trial} JSON on stdin, prints a trial JSON object as its last stdout line")
    r.add_argument("--verify", help="read-only command; reads {case, trial} JSON, prints {final_state: ...}")
    r.add_argument("--k", type=int, default=3, help="trials per case (default 3)")
    r.add_argument("--out", help="run directory (default runs/<utc timestamp>)")
    r.add_argument("--timeout", type=float, default=120, help="seconds per agent/verifier call")
    r.add_argument("--budget", help="budget.json: max_trials, max_usd, max_wall_seconds")
    r.add_argument("--prices", help="prices.json: {model: {input_per_mtok, output_per_mtok}} (USD)")
    r.add_argument("--sandbox", action="store_true", help="declare the agent runs against sandbox/test systems")
    r.add_argument("--allow-side-effects", action="store_true", help="accept real-world side effects")
    r.add_argument("--verifier-reviewed", action="store_true", help="proceed although the verifier contains write-like code")
    r.set_defaults(fn=cmd_run)

    g = sub.add_parser("grade", help="grade trials deterministically")
    g.add_argument("--cases", required=True)
    g.add_argument("--trials", required=True)
    g.add_argument("--out")
    g.set_defaults(fn=cmd_grade)

    rp = sub.add_parser("report", help="aggregate grades, apply a gate, set the exit code")
    rp.add_argument("--grades", required=True)
    rp.add_argument("--trials")
    rp.add_argument("--gate")
    rp.add_argument("--prices")
    rp.add_argument("--out")
    rp.add_argument("--title", default="Agent evaluation report")
    rp.set_defaults(fn=cmd_report)

    u = sub.add_parser("upload", help="optional: send a graded run to Enprompta (dry run unless --send)")
    u.add_argument("--cases", required=True)
    u.add_argument("--trials", required=True)
    u.add_argument("--grades", required=True)
    u.add_argument("--name", required=True, help="experiment name (make it specific; runs with the same name are grouped)")
    u.add_argument("--project-id")
    u.add_argument("--base-url", default=os.environ.get("ENPROMPTA_BASE_URL", "https://enprompta.com"))
    u.add_argument("--send", action="store_true")
    u.set_defaults(fn=cmd_upload)

    n = sub.add_parser("normalize", help="convert an OpenAI/Anthropic message log to a transcript")
    n.add_argument("file")
    n.set_defaults(fn=cmd_normalize)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")  # Windows consoles default to cp1252
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except ConfigError as exc:
        print(f"[agent-eval] error: {exc}", file=sys.stderr)
        return EXIT[ERROR]
    except FileNotFoundError as exc:
        print(f"[agent-eval] error: {exc}", file=sys.stderr)
        return EXIT[ERROR]


if __name__ == "__main__":
    sys.exit(main())
