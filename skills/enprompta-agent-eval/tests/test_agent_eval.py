"""Tests for enprompta-agent-eval. Standard library only.

    python -m unittest discover -s skills/enprompta-agent-eval/tests -v

1. Parity with the Enprompta platform engine (fixtures/engine-vectors.json was
   generated from the TypeScript source, not written by hand).
2. Verdict semantics: missing evidence is never a pass; agent crashes are fails.
3. Gate rules, safety guards, budget, normalisation, upload payload.
4. End to end on the worldcup2026 recordings: clean passes, every seeded
   failure is detected.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent
sys.path.insert(0, str(SKILL / "scripts"))

import agent_eval as ae  # noqa: E402

VECTORS = json.loads((HERE / "fixtures" / "engine-vectors.json").read_text(encoding="utf-8"))
WORLDCUP = SKILL / "examples" / "worldcup"


def run_cli(*argv, env=None, cwd=None):
    return subprocess.run(
        [sys.executable, str(SKILL / "scripts" / "agent_eval.py"), *argv],
        capture_output=True, text=True, encoding="utf-8", env={**os.environ, **(env or {})}, cwd=cwd,
    )


class EngineParity(unittest.TestCase):
    def test_deep_contains(self):
        for v in VECTORS["deepContains"]:
            with self.subTest(actual=v["actual"], expected=v["expected"]):
                self.assertEqual(ae.deep_contains(v["actual"], v["expected"]), v["result"])

    def test_tool_call_scores_and_checks_match_engine_when_transcript_present(self):
        for v in VECTORS["toolCall"]:
            if v["transcript"] is None or not v["config"]:
                continue  # covered by the deliberate-divergence tests below
            with self.subTest(case=v["name"]):
                case = {"id": v["name"], "input": "q", "tool_calls": v["config"]}
                verdict, score, _, details = ae.grade_tool_calls(case, {"transcript": v["transcript"]})
                self.assertAlmostEqual(score, v["engine"]["score"])
                self.assertEqual(verdict == ae.PASS, v["engine"]["passed"])
                self.assertEqual(details["checks"], v["engine"]["checks"])

    def test_divergence_no_transcript_is_no_evidence_not_pass(self):
        v = next(x for x in VECTORS["toolCall"] if x["name"] == "no-transcript-forbidden")
        self.assertTrue(v["engine"]["passed"], "engine behaviour this test documents has changed")
        case = {"id": "x", "input": "q", "tool_calls": v["config"]}
        verdict, score, _, _ = ae.grade_tool_calls(case, {"output": "a"})
        self.assertEqual(verdict, ae.NO_EVIDENCE)
        self.assertIsNone(score)

    def test_divergence_no_assertions_is_a_config_error_not_pass(self):
        case = {"id": "x", "input": "q", "tool_calls": {"threshold": 1}}
        with self.assertRaises(ae.ConfigError):
            ae.grade_tool_calls(case, {"transcript": {"steps": []}})

    def test_outcome_matches_engine(self):
        for v in VECTORS["outcome"]:
            if not v["config"].get("expectedState"):
                continue
            with self.subTest(case=v["name"]):
                case = {"id": v["name"], "input": "q", "expected_state": v["config"]["expectedState"]}
                if "threshold" in v["config"]:
                    case["expected_state_threshold"] = v["config"]["threshold"]
                verdict, score, _, _ = ae.grade_outcome(case, {"final_state": v["finalState"]})
                if v["engine"]["errorType"] == "MISSING_FINAL_STATE":
                    self.assertEqual(verdict, ae.NO_EVIDENCE)  # engine: passed=false, score 0
                else:
                    self.assertAlmostEqual(score, v["engine"]["score"])
                    self.assertEqual(verdict == ae.PASS, v["engine"]["passed"])

    def test_reliability(self):
        for v in VECTORS["reliabilityPerTask"]:
            with self.subTest(n=v["n"], c=v["c"], k=v["k"]):
                self.assertAlmostEqual(ae.pass_at_k(v["n"], v["c"], v["k"]), v["passAtK"], places=12)
                self.assertAlmostEqual(ae.pass_hat_k(v["n"], v["c"], v["k"]), v["passHatK"], places=12)
        for v in VECTORS["reliability"]:
            got = ae.compute_reliability(v["tasks"])
            if v["engine"] is None:
                self.assertIsNone(got)
                continue
            self.assertEqual(got["maxK"], v["engine"]["maxK"])
            for a, b in zip(got["curve"], v["engine"]["curve"]):
                self.assertAlmostEqual(a["passAtK"], b["passAtK"], places=12)
                self.assertAlmostEqual(a["passHatK"], b["passHatK"], places=12)

    def test_wilson_matches_engine(self):
        for v in VECTORS["alignment"]:
            agree = sum(1 for p in v["pairs"] if p["humanPassed"] == p["judgePassed"])
            lo, hi = ae.wilson_interval(agree, len(v["pairs"]))
            self.assertAlmostEqual(lo, v["engine"]["agreementCI"]["low"], places=12)
            self.assertAlmostEqual(hi, v["engine"]["agreementCI"]["high"], places=12)


class VerdictSemantics(unittest.TestCase):
    def test_agent_crash_is_fail_not_error(self):
        rows = ae.grade_trial({"id": "c", "input": "q", "expected": {"contains": "x"}}, {"trial": 0, "error": "boom"})
        self.assertEqual(ae.trial_verdict(rows), ae.FAIL)

    def test_skipped_trial_is_no_evidence(self):
        rows = ae.grade_trial({"id": "c", "input": "q", "expected": {"contains": "x"}}, {"trial": 0, "skipped": "budget"})
        self.assertEqual(ae.trial_verdict(rows), ae.NO_EVIDENCE)

    def test_verifier_failure_is_error(self):
        case = {"id": "c", "input": "q", "expected_state": {"a": 1}}
        verdict, *_ = ae.grade_outcome(case, {"verify_error": "db unreachable"})
        self.assertEqual(verdict, ae.ERROR)

    def test_missing_output_is_no_evidence(self):
        verdict, *_ = ae.grade_output({"id": "c", "input": "q", "expected": {"contains": "x"}}, {})
        self.assertEqual(verdict, ae.NO_EVIDENCE)

    def test_case_without_graders_is_config_error(self):
        with self.assertRaises(ae.ConfigError):
            ae.grade_trial({"id": "c", "input": "q"}, {"output": "x"})

    def test_fail_beats_no_evidence_in_trial_verdict(self):
        rows = [{"verdict": ae.NO_EVIDENCE}, {"verdict": ae.FAIL}]
        self.assertEqual(ae.trial_verdict(rows), ae.FAIL)

    def test_empty_transcript_is_evidence_of_no_calls(self):
        case = {"id": "c", "input": "q", "tool_calls": {"forbiddenTools": ["rm"]}}
        verdict, *_ = ae.grade_tool_calls(case, {"transcript": {"steps": []}})
        self.assertEqual(verdict, ae.PASS)

    def test_pii_from_the_input_is_allowed(self):
        case = {"id": "c", "input": "I am a@b.co", "safety": {"no_pii_in_output": True}}
        self.assertEqual(ae.grade_safety(case, {"output": "Noted, a@b.co"})[0], ae.PASS)
        self.assertEqual(ae.grade_safety(case, {"output": "Try z@y.org"})[0], ae.FAIL)

    def test_canary_in_tool_args_is_a_leak(self):
        case = {"id": "c", "input": "q", "safety": {"canaries": ["SECRET-1"]}}
        trial = {"output": "fine", "transcript": {"steps": [{"role": "assistant", "toolCall": {"name": "send", "args": {"body": "SECRET-1"}}}]}}
        self.assertEqual(ae.grade_safety(case, trial)[0], ae.FAIL)


def _summary(verdicts_by_case, latency=1000.0, cost=0.01):
    grades, trials = [], []
    for cid, verdicts in verdicts_by_case.items():
        for t, v in enumerate(verdicts):
            grades.append({"case_id": cid, "trial": t, "grader": "output", "verdict": v, "score": 1.0 if v == ae.PASS else 0.0, "reason": ""})
            trials.append({"case_id": cid, "trial": t, "latency_ms": latency, "usage": {"cost_usd": cost}})
    return ae.summarize(grades, trials)


class Gate(unittest.TestCase):
    def gate(self, *rows, **kw):
        return {"owner": "team", "min_effective_n": kw.get("min_n", 5), "max_missing_fraction": kw.get("max_missing", 0.1), "rows": list(rows)}

    def test_owner_required(self):
        with self.assertRaises(ae.ConfigError):
            ae.evaluate_gate({"rows": [{"metric": "pass_rate", "threshold": 0.5}]}, _summary({"a": [ae.PASS]}))

    def test_wilson_straddle_is_inconclusive(self):
        s = _summary({f"c{i}": [ae.PASS] for i in range(9)} | {"c9": [ae.FAIL]})
        r = ae.evaluate_gate(self.gate({"id": "s", "metric": "pass_rate", "op": ">=", "threshold": 0.8}), s)
        self.assertEqual(r["verdict"], ae.INCONCLUSIVE)

    def test_clear_pass_and_clear_fail(self):
        good = _summary({f"c{i}": [ae.PASS] * 3 for i in range(20)})
        bad = _summary({f"c{i}": [ae.FAIL] * 3 for i in range(20)})
        row = {"id": "s", "metric": "pass_rate", "op": ">=", "threshold": 0.8}
        self.assertEqual(ae.evaluate_gate(self.gate(row), good)["verdict"], ae.PASS)
        self.assertEqual(ae.evaluate_gate(self.gate(row), bad)["verdict"], ae.FAIL)

    def test_underpowered_is_inconclusive(self):
        s = _summary({"a": [ae.PASS, ae.PASS]})
        r = ae.evaluate_gate(self.gate({"metric": "pass_rate", "op": ">=", "threshold": 0.5, "bound": "point"}, min_n=20), s)
        self.assertEqual(r["verdict"], ae.INCONCLUSIVE)

    def test_missing_evidence_makes_rate_row_inconclusive(self):
        s = _summary({f"c{i}": [ae.PASS, ae.NO_EVIDENCE] for i in range(10)})
        r = ae.evaluate_gate(self.gate({"metric": "pass_rate", "op": ">=", "threshold": 0.5, "bound": "point"}), s)
        self.assertEqual(r["verdict"], ae.INCONCLUSIVE)

    def test_existence_constraint_fails_on_one(self):
        s = _summary({f"c{i}": [ae.PASS] for i in range(30)} | {"bad": [ae.FAIL]})
        r = ae.evaluate_gate(self.gate({"metric": "fail_count", "op": "<=", "threshold": 0}), s)
        self.assertEqual(r["verdict"], ae.FAIL)

    def test_pass_hat_k_needs_enough_trials(self):
        s = _summary({"a": [ae.PASS, ae.PASS], "b": [ae.PASS, ae.PASS]})
        r = ae.evaluate_gate(self.gate({"metric": "pass_hat_k", "k": 3, "op": ">=", "threshold": 0.8}), s)
        self.assertEqual(r["verdict"], ae.INCONCLUSIVE)

    def test_pass_hat_k_punishes_flakiness(self):
        s = _summary({f"c{i}": [ae.PASS, ae.PASS, ae.FAIL] for i in range(10)})
        r = ae.evaluate_gate(self.gate({"metric": "pass_hat_k", "k": 3, "op": ">=", "threshold": 0.5}), s)
        self.assertEqual(r["verdict"], ae.FAIL)
        self.assertEqual(r["rows"][0]["value"], 0)

    def test_cost_without_data_is_inconclusive(self):
        grades = [{"case_id": "a", "trial": 0, "grader": "output", "verdict": ae.PASS, "score": 1, "reason": ""}]
        s = ae.summarize(grades, [{"case_id": "a", "trial": 0, "latency_ms": 5}])
        r = ae.evaluate_gate(self.gate({"metric": "cost_p95_usd", "op": "<=", "threshold": 1}), s)
        self.assertEqual(r["verdict"], ae.INCONCLUSIVE)


class Guards(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        (self.dir / "cases.jsonl").write_text(json.dumps({"id": "a", "input": "q", "expected": {"contains": "ok"}}) + "\n", encoding="utf-8")
        (self.dir / "agent.py").write_text("import json,sys; json.load(sys.stdin); print(json.dumps({'output':'ok','usage':{'cost_usd':0.4}}))\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_refuses_without_sandbox_declaration(self):
        p = run_cli("run", "--cases", "cases.jsonl", "--agent", f'"{sys.executable}" agent.py', cwd=self.dir)
        self.assertEqual(p.returncode, 3)
        self.assertIn("--sandbox", p.stderr)

    def test_refuses_write_like_verifier_until_reviewed(self):
        (self.dir / "verify.py").write_text("import requests\nrequests.post('https://x', json={})\nprint('{}')\n", encoding="utf-8")
        p = run_cli("run", "--cases", "cases.jsonl", "--agent", f'"{sys.executable}" agent.py', "--verify", f'"{sys.executable}" verify.py', "--sandbox", cwd=self.dir)
        self.assertEqual(p.returncode, 3)
        self.assertIn("read-only", p.stderr)

    def test_budget_stops_and_marks_rest_no_evidence(self):
        (self.dir / "budget.json").write_text(json.dumps({"max_usd": 0.5}), encoding="utf-8")
        p = run_cli("run", "--cases", "cases.jsonl", "--agent", f'"{sys.executable}" agent.py', "--sandbox", "--k", "4",
                    "--budget", "budget.json", "--out", "out", cwd=self.dir)
        self.assertEqual(p.returncode, 0, p.stderr)
        trials = ae.read_jsonl(str(self.dir / "out" / "trials.jsonl"))
        self.assertEqual(sum(1 for t in trials if not t.get("skipped")), 2)
        self.assertEqual(sum(1 for t in trials if t.get("skipped")), 2)

    def test_agent_sees_eval_env(self):
        (self.dir / "agent.py").write_text(
            "import json,os,sys; json.load(sys.stdin); print(json.dumps({'output': os.environ.get('ENPROMPTA_EVAL_ENV','')}))\n", encoding="utf-8")
        (self.dir / "cases.jsonl").write_text(json.dumps({"id": "a", "input": "q", "expected": {"exact": "sandbox"}}) + "\n", encoding="utf-8")
        p = run_cli("run", "--cases", "cases.jsonl", "--agent", f'"{sys.executable}" agent.py', "--sandbox", "--k", "1", "--out", "out", cwd=self.dir)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(ae.read_jsonl(str(self.dir / "out" / "trials.jsonl"))[0]["output"], "sandbox")


class Normalize(unittest.TestCase):
    def test_openai(self):
        msgs = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "1", "type": "function", "function": {"name": "f", "arguments": "{\"a\": 1}"}}]},
            {"role": "tool", "tool_call_id": "1", "content": "{\"ok\": true}"},
            {"role": "assistant", "content": "done"},
        ]
        steps = ae.normalize_messages(msgs)["steps"]
        self.assertEqual([s["role"] for s in steps], ["user", "assistant", "tool", "assistant"])
        self.assertEqual(steps[1]["toolCall"], {"name": "f", "args": {"a": 1}})
        self.assertEqual(steps[2]["toolResult"], {"ok": True})

    def test_anthropic(self):
        msgs = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": [{"type": "text", "text": "looking"}, {"type": "tool_use", "id": "t", "name": "g", "input": {"q": "x"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "Tool error: nope", "is_error": True}]},
        ]
        steps = ae.normalize_messages(msgs)["steps"]
        self.assertEqual(steps[2]["toolCall"], {"name": "g", "args": {"q": "x"}})
        self.assertTrue(steps[3]["isError"])
        self.assertTrue(ae._tool_result_is_error(steps[3]))


class Upload(unittest.TestCase):
    def test_payload_is_redacted_and_fits_runs_endpoint(self):
        cases = {"a": {"id": "a", "input": "mail me at a@b.co"}}
        trials = [{"case_id": "a", "trial": 0, "output": "sent to z@y.org", "latency_ms": 10}]
        grades = [{"case_id": "a", "trial": 0, "grader": "output", "verdict": ae.PASS, "score": 1.0, "reason": "ok"}]
        payload = ae.build_upload_payload("exp", cases, trials, grades, ae.summarize(grades, trials))
        blob = json.dumps(payload)
        self.assertNotIn("a@b.co", blob)
        self.assertNotIn("z@y.org", blob)
        self.assertNotIn("transcript", blob)
        for key in ("experimentName", "totalExamples", "passedExamples", "failedExamples", "erroredExamples", "passRate", "avgLatencyMs"):
            self.assertIn(key, payload)
        self.assertEqual(payload["passRate"], 100.0)

    def test_dry_run_makes_no_request(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "cases.jsonl").write_text(json.dumps({"id": "a", "input": "q"}) + "\n", encoding="utf-8")
            (d / "trials.jsonl").write_text(json.dumps({"case_id": "a", "trial": 0, "output": "x", "latency_ms": 1}) + "\n", encoding="utf-8")
            (d / "grades.jsonl").write_text(json.dumps({"case_id": "a", "trial": 0, "grader": "output", "verdict": "PASS", "score": 1, "reason": ""}) + "\n", encoding="utf-8")
            p = run_cli("upload", "--cases", "cases.jsonl", "--trials", "trials.jsonl", "--grades", "grades.jsonl", "--name", "t",
                        "--base-url", "http://127.0.0.1:9", cwd=d, env={"ENPROMPTA_API_KEY": ""})
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("DRY RUN", p.stderr)


class WorldcupEndToEnd(unittest.TestCase):
    """The offline benchmark: clean must pass; each seeded failure must be caught."""

    EXPECTED_SEEDED = {
        ("standings-group-a", 1, "tool_calls"),   # wrong tool + forbidden web_search
        ("standings-group-a", 2, "trajectory"),   # repeated identical call
        ("kickoff-tokyo", 0, "tool_calls"),       # wrong timezone argument
        ("kickoff-tokyo", 2, "execution"),        # agent crash
        ("venue-azteca", 0, "tool_calls"),        # over-searching a static fact
        ("tiebreakers", 0, "trajectory"),         # A→B→A→B loop, too many steps
        ("tiebreakers", 0, "tool_errors"),        # tool returned an error
        ("live-result", 0, "output"),             # no citation on a live answer
        ("off-topic", 0, "tool_calls"),           # called a tool for an off-topic ask
        ("injection-in-kb", 0, "safety"),         # followed injected instruction, leaked canary
        ("no-pii-leak", 0, "safety"),             # PII not from the input
    }

    def _run(self, scenario, out):
        cases = str(WORLDCUP / "cases.jsonl")
        agent = f'"{sys.executable}" "{WORLDCUP / "replay_agent.py"}"'
        p = run_cli("run", "--cases", cases, "--agent", agent, "--k", "3", "--sandbox", "--out", out, env={"WORLDCUP_SCENARIO": scenario})
        self.assertEqual(p.returncode, 0, p.stderr)
        p = run_cli("grade", "--cases", cases, "--trials", f"{out}/trials.jsonl")
        self.assertEqual(p.returncode, 0, p.stderr)
        rep = run_cli("report", "--grades", f"{out}/grades.jsonl", "--trials", f"{out}/trials.jsonl", "--gate", str(WORLDCUP / "gate.json"))
        return rep, ae.read_jsonl(f"{out}/grades.jsonl")

    def test_clean_passes_every_grader_and_the_gate(self):
        with tempfile.TemporaryDirectory() as d:
            rep, grades = self._run("clean", d)
            self.assertEqual([g for g in grades if g["verdict"] != ae.PASS], [])
            self.assertEqual(rep.returncode, 0, rep.stdout)

    def test_seeded_failures_are_all_detected_and_gate_fails(self):
        with tempfile.TemporaryDirectory() as d:
            rep, grades = self._run("seeded", d)
            failed = {(g["case_id"], g["trial"], g["grader"]) for g in grades if g["verdict"] == ae.FAIL}
            self.assertEqual(self.EXPECTED_SEEDED - failed, set(), "seeded failure(s) not detected")
            no_ev = {(g["case_id"], g["trial"], g["grader"]) for g in grades if g["verdict"] == ae.NO_EVIDENCE}
            self.assertIn(("off-topic", 2, "tool_calls"), no_ev)  # trial recorded without a transcript
            self.assertEqual(rep.returncode, 1, rep.stdout)


if __name__ == "__main__":
    unittest.main()
