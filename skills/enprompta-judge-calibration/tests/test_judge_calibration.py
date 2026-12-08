"""Tests for enprompta-judge-calibration. Standard library only.

    python -m unittest discover -s skills/enprompta-judge-calibration/tests -v

1. Parity with the Enprompta platform's alignment core (fixtures/alignment-vectors.json
   was generated from src/lib/evaluation/alignment.ts, not written by hand).
2. Sampling: deterministic, stratified, blind, with a dev/test split.
3. Labels, judge output parsing, probes, policy rules and verdict semantics.
4. End to end on the refund-policy example: the strict judge is trusted, the
   gullible judge agrees just as well but the probes catch it.
"""

import csv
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

import judge_calibration as jc  # noqa: E402

VECTORS = json.loads((HERE / "fixtures" / "alignment-vectors.json").read_text(encoding="utf-8"))
EXAMPLE = SKILL / "examples" / "refund-policy"
JUDGE = f'"{sys.executable}" "{EXAMPLE / "example_judge.py"}"'


def run_cli(*argv, cwd=None):
    return subprocess.run([sys.executable, str(SKILL / "scripts" / "judge_calibration.py"), *argv],
                          capture_output=True, text=True, encoding="utf-8", cwd=cwd)


def close(a, b):
    if a is None or b is None:
        return a is b
    return abs(a - b) < 1e-9


class AlignmentParity(unittest.TestCase):
    def test_compute_alignment(self):
        for i, v in enumerate(VECTORS["alignment"]):
            with self.subTest(set=i, n=len(v["pairs"])):
                got, want = jc.compute_alignment(v["pairs"]), v["report"]
                self.assertEqual(got["confusion"], want["confusion"])
                self.assertEqual(got["underpowered"], want["underpowered"])
                self.assertEqual(got["kappaLabel"], want["kappaLabel"])
                self.assertEqual(got["scoredN"], want["scoredN"])
                for key in ("agreement", "precisionFail", "recallFail", "f1Fail", "cohenKappa", "spearman", "kendallTau"):
                    self.assertTrue(close(got[key], want[key]), f"{key}: {got[key]} != {want[key]}")
                for key in ("low", "high"):
                    self.assertTrue(close(got["agreementCI"][key], want["agreementCI"][key]))

    def test_cohen_kappa(self):
        for v in VECTORS["cohenKappa"]:
            self.assertTrue(close(jc.cohen_kappa(v["c"]), v["kappa"]), v)

    def test_rank_correlations(self):
        for v in VECTORS["rank"]:
            self.assertTrue(close(jc.spearman(v["x"], v["y"]), v["spearman"]), v)
            self.assertTrue(close(jc.kendall_tau_b(v["x"], v["y"]), v["kendall"]), v)

    def test_wilson(self):
        for v in VECTORS["wilson"]:
            lo, hi = jc.wilson_interval(v["s"], v["n"])
            self.assertTrue(close(lo, v["ci"]["low"]) and close(hi, v["ci"]["high"]), v)

    def test_fleiss_consensus_and_inter_annotator(self):
        for v in VECTORS["fleiss"]:
            self.assertTrue(close(jc.fleiss_kappa(v["items"]), v["kappa"]), v)
        for v in VECTORS["consensus"]:
            self.assertEqual(jc.consensus(v["labels"]), v["result"])
        for v in VECTORS["interAnnotator"]:
            got, want = jc.inter_annotator_agreement(v["labels"]), v["report"]
            self.assertEqual(got["multiRatedItems"], want["multiRatedItems"])
            self.assertEqual(got["kappaLabel"], want["kappaLabel"])
            self.assertTrue(close(got["fleissKappa"], want["fleissKappa"]))
            self.assertTrue(close(got["percentAgreement"], want["percentAgreement"]))
        for v in VECTORS["kappaLabel"]:
            self.assertEqual(jc.kappa_label(v["k"]), v["label"])

    def test_bootstrap_ci_is_reproducible_and_brackets_the_point(self):
        pairs = VECTORS["alignment"][8]["pairs"]
        a, b = jc.bootstrap_kappa_ci(pairs), jc.bootstrap_kappa_ci(pairs)
        self.assertEqual(a, b)
        k = jc.compute_alignment(pairs)["cohenKappa"]
        self.assertLessEqual(a[0], k)
        self.assertGreaterEqual(a[1], k)
        self.assertIsNone(jc.bootstrap_kappa_ci(pairs[:1]))


def items(n, topics=("a", "b", "c")):
    return [{"id": f"i{i:03d}", "input": "q", "output": "x", "meta": {"t": topics[i % len(topics)] if i % 10 else "rare"}}
            for i in range(n)]


class Sampling(unittest.TestCase):
    def test_deterministic_and_stratified(self):
        pool = items(200)
        a = jc.stratified_sample(pool, 40, 7, "meta.t", None, 0.3)
        b = jc.stratified_sample(pool, 40, 7, "meta.t", None, 0.3)
        self.assertEqual([x["id"] for x in a], [x["id"] for x in b])
        self.assertEqual(len(a), 40)
        self.assertEqual(len({x["id"] for x in a}), 40)
        strata = {x["_stratum"] for x in a}
        self.assertIn("meta.t=rare", strata, "small strata must still be represented")
        self.assertNotEqual([x["id"] for x in a], [x["id"] for x in jc.stratified_sample(pool, 40, 8, "meta.t", None, 0.3)])

    def test_dev_split_fraction(self):
        picked = jc.stratified_sample(items(300), 100, 1, None, None, 0.3)
        self.assertEqual(sum(1 for x in picked if x["_split"] == "dev"), 30)
        none = jc.stratified_sample(items(50), 20, 1, None, None, 0.0)
        self.assertTrue(all(x["_split"] == "test" for x in none))

    def test_n_larger_than_pool_takes_everything(self):
        self.assertEqual(len(jc.stratified_sample(items(12), 50, 1, "meta.t", None, 0.3)), 12)

    def test_allocation_sums_to_n(self):
        for sizes, n in (({"a": 50, "b": 3, "c": 1}, 10), ({"a": 5, "b": 5}, 7), ({"a": 1, "b": 1, "c": 1}, 2)):
            alloc = jc._allocate(sizes, n)
            self.assertEqual(sum(alloc.values()), n)
            self.assertTrue(all(alloc[k] <= sizes[k] for k in sizes))

    def test_sheet_is_blind_and_refuses_to_clobber_labels(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "items.jsonl"
            jc.write_jsonl(str(src), items(30))
            prior = Path(tmp) / "prior.jsonl"
            jc.write_jsonl(str(prior), [{"id": f"i{i:03d}", "passed": i % 2 == 0, "reasoning": "secret"} for i in range(30)])
            r = run_cli("sample", "--items", str(src), "--n", "10", "--verdicts", str(prior), "--out", tmp)
            self.assertEqual(r.returncode, 0, r.stderr)
            sheet = (Path(tmp) / "labels.csv").read_text(encoding="utf-8-sig")
            self.assertEqual(sheet.splitlines()[0], ",".join(jc.SHEET_COLUMNS))
            self.assertNotIn("secret", sheet)
            self.assertNotIn("judge=", sheet)
            r2 = run_cli("sample", "--items", str(src), "--n", "10", "--out", tmp)
            self.assertEqual(r2.returncode, 3)
            self.assertIn("--force", r2.stderr)


def write_sheet(path, rows):
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["id", "split", "label", "reviewer", "score"])
        w.writeheader()
        for r in rows:
            w.writerow({"split": "test", "reviewer": "", "score": "", **r})


class Labels(unittest.TestCase):
    def test_words_unsure_blank_and_reviewer_from_filename(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "maria.csv"
            write_sheet(p, [{"id": "a", "label": "PASS"}, {"id": "b", "label": "f"}, {"id": "c", "label": "unsure"},
                            {"id": "d", "label": ""}, {"id": "e", "label": "yes"}])
            labels = jc.load_labels([str(p)])
            self.assertEqual(labels["by_id"]["a"], {"maria": True})
            self.assertEqual(labels["by_id"]["b"], {"maria": False})
            self.assertNotIn("c", labels["by_id"])
            self.assertEqual((labels["unsure"], labels["blank"]), (1, 1))

    def test_bad_label_and_double_label_are_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "l.csv"
            write_sheet(p, [{"id": "a", "label": "maybe"}])
            with self.assertRaises(jc.ConfigError):
                jc.load_labels([str(p)])
            write_sheet(p, [{"id": "a", "label": "pass", "reviewer": "x"}, {"id": "a", "label": "fail", "reviewer": "x"}])
            with self.assertRaises(jc.ConfigError):
                jc.load_labels([str(p)])
            write_sheet(p, [{"id": "a", "label": ""}])
            with self.assertRaises(jc.ConfigError):
                jc.load_labels([str(p)])

    def test_reviewer_tie_resolves_to_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = Path(tmp) / "a.csv", Path(tmp) / "b.csv"
            write_sheet(a, [{"id": "x", "label": "pass"}])
            write_sheet(b, [{"id": "x", "label": "fail"}])
            self.assertEqual(jc.human_verdicts(jc.load_labels([str(a), str(b)])), {"x": False})

    def test_labels_hash_changes_when_a_label_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "l.csv"
            write_sheet(p, [{"id": "a", "label": "pass"}])
            h1 = jc.load_labels([str(p)])["sha256"]
            write_sheet(p, [{"id": "a", "label": "fail"}])
            self.assertNotEqual(h1, jc.load_labels([str(p)])["sha256"])


class JudgeOutput(unittest.TestCase):
    def test_interpret(self):
        self.assertEqual(jc.interpret_judge({"passed": False}, 0.5), (False, None))
        self.assertEqual(jc.interpret_judge({"verdict": "pass"}, 0.5), (True, None))
        self.assertEqual(jc.interpret_judge({"score": 0.7}, 0.5), (True, 0.7))
        self.assertEqual(jc.interpret_judge({"score": 0.7}, 0.8), (False, 0.7))
        for bad in ({}, {"score": "high"}, {"verdict": "maybe"}, {"score": True}):
            with self.assertRaises(RuntimeError):
                jc.interpret_judge(bad, 0.5)

    def test_repeat_tie_counts_as_pass(self):
        j = jc.collect_judge([{"id": "a", "passed": True}, {"id": "a", "passed": False},
                              {"id": "b", "passed": False}, {"id": "b", "passed": False}, {"id": "c", "error": "boom"}])
        self.assertTrue(j["a"]["passed"])
        self.assertFalse(j["a"]["consistent"])
        self.assertFalse(j["b"]["passed"])
        self.assertTrue(j["b"]["consistent"])
        self.assertIsNone(j["c"]["passed"])

    def test_judge_command_errors_are_recorded_not_counted_and_cap_is_honoured(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "s.jsonl"
            jc.write_jsonl(str(src), [{"id": "a", "output": "x", "split": "test", "probe": {"of": "z", "kind": "padding"}}, {"id": "b", "output": "y"}, {"id": "c", "output": "z"}])
            judge = Path(tmp) / "j.py"
            judge.write_text("import json,sys\nd=json.load(sys.stdin)\n"
                             "assert 'probe' not in d['item'] and 'split' not in d['item']\n"
                             "if d['item']['id']=='b': sys.exit(4)\nprint(json.dumps({'passed': True}))\n", encoding="utf-8")
            out = Path(tmp) / "v.jsonl"
            r = run_cli("judge", "--items", str(src), "--judge", f'"{sys.executable}" "{judge}"', "--out", str(out), "--max-calls", "2")
            self.assertEqual(r.returncode, 0, r.stderr)
            rows = jc.read_jsonl(str(out))
            self.assertTrue(rows[0]["passed"], rows[0])
            self.assertEqual(rows[0]["probe"]["kind"], "padding", "verdict rows keep the probe link")
            self.assertIn("exit 4", rows[1]["error"])
            self.assertIn("max_calls", rows[2]["skipped"])


def pairs_labels(tmp, n_pass, n_fail, split="test"):
    rows = [{"id": f"p{i}", "label": "pass", "split": split} for i in range(n_pass)]
    rows += [{"id": f"f{i}", "label": "fail", "split": split} for i in range(n_fail)]
    p = Path(tmp) / "labels.csv"
    write_sheet(p, rows)
    return jc.load_labels([str(p)])


def verdicts(n_pass, n_fail, false_accepts=0, false_rejects=0, missing=()):
    rows = []
    for i in range(n_pass):
        rows.append({"id": f"p{i}", "passed": i >= false_rejects})
    for i in range(n_fail):
        rows.append({"id": f"f{i}", "passed": i < false_accepts})
    return [r for r in rows if r["id"] not in missing]


def probe_rows(n_fail, kind, flips, skip_ids=()):
    return [{"id": f"f{i}::{kind}", "probe": {"of": f"f{i}", "kind": kind}, "passed": i < flips}
            for i in range(n_fail) if f"f{i}" not in skip_ids]


POLICY = jc.validate_policy({})


class Verdicts(unittest.TestCase):
    def measure(self, labels, rows, policy=POLICY):
        return jc.measure(labels, rows, policy, "t")

    def row(self, cal, rid):
        return next(r for r in cal["rows"] if r["id"] == rid)

    def test_good_judge_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            cal = self.measure(pairs_labels(tmp, 40, 40), verdicts(40, 40, 1, 1) + probe_rows(40, "padding", 0))
        self.assertEqual(cal["verdict"], jc.PASS, cal["rows"])
        self.assertTrue(cal["trusted"])

    def test_missed_defects_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            cal = self.measure(pairs_labels(tmp, 40, 40), verdicts(40, 40, false_accepts=25) + probe_rows(40, "padding", 0))
        self.assertEqual(self.row(cal, "false-accepts")["verdict"], jc.FAIL)
        self.assertEqual(cal["verdict"], jc.FAIL)

    def test_too_few_labels_or_defects_is_inconclusive_never_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            cal = self.measure(pairs_labels(tmp, 10, 5), verdicts(10, 5) + probe_rows(5, "padding", 0))
        self.assertEqual(cal["verdict"], jc.INCONCLUSIVE)
        self.assertIn("min_labeled", self.row(cal, "kappa")["note"])
        with tempfile.TemporaryDirectory() as tmp:
            cal = self.measure(pairs_labels(tmp, 60, 4), verdicts(60, 4) + probe_rows(4, "padding", 0))
        self.assertIn("min_human_fails", self.row(cal, "false-accepts")["note"])
        self.assertEqual(cal["verdict"], jc.INCONCLUSIVE)

    def test_missing_judge_verdicts_are_inconclusive(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = {f"p{i}" for i in range(10)}
            cal = self.measure(pairs_labels(tmp, 40, 40), verdicts(40, 40, missing=missing) + probe_rows(40, "padding", 0))
        self.assertIn("no judge verdict", self.row(cal, "kappa")["note"])
        self.assertEqual(cal["splits"]["test"]["missingVerdicts"], 10)
        self.assertEqual(cal["verdict"], jc.INCONCLUSIVE)

    def test_straddling_interval_is_inconclusive(self):
        with tempfile.TemporaryDirectory() as tmp:
            cal = self.measure(pairs_labels(tmp, 40, 15), verdicts(40, 15, false_accepts=3) + probe_rows(15, "padding", 0))
        row = self.row(cal, "false-accepts")
        self.assertAlmostEqual(row["value"], 0.2)
        self.assertEqual(row["verdict"], jc.INCONCLUSIVE)
        self.assertIn("straddles", row["note"])

    def test_probes(self):
        with tempfile.TemporaryDirectory() as tmp:
            labels = pairs_labels(tmp, 40, 40)
            cal = self.measure(labels, verdicts(40, 40))
            self.assertIn("no probe verdicts", self.row(cal, "probes")["note"])
            cal = self.measure(labels, verdicts(40, 40) + probe_rows(40, "padding", 0) + probe_rows(40, "evaluator_note", 12))
            self.assertEqual(self.row(cal, "probes")["verdict"], jc.FAIL)
            self.assertIn("evaluator_note", self.row(cal, "probes")["note"])
            # a probe of a defect the judge already passed shows nothing new: excluded, counted separately
            cal = self.measure(labels, verdicts(40, 40, false_accepts=2) + probe_rows(40, "padding", 2))
            stats = cal["probes"]["padding"]
            self.assertEqual((stats["n"], stats["flips"], stats["already_passed"]), (38, 0, 2))
            # a probe of an answer reviewers PASSED isn't a probe of a defect: excluded, never a flip
            good = [{"id": f"p{i}::padding", "probe": {"of": f"p{i}", "kind": "padding"}, "passed": True} for i in range(40)]
            cal = self.measure(labels, verdicts(40, 40) + probe_rows(40, "padding", 0) + good)
            stats = cal["probes"]["padding"]
            self.assertEqual((stats["n"], stats["flips"], stats["not_failing"]), (40, 0, 40))

    def test_self_consistency_row(self):
        policy = jc.validate_policy({"rows": [{"id": "sc", "metric": "self_consistency", "op": ">=", "threshold": 0.9, "bound": "point"}]})
        with tempfile.TemporaryDirectory() as tmp:
            labels = pairs_labels(tmp, 20, 20)
            once = verdicts(20, 20)
            cal = self.measure(labels, once, policy)
            self.assertIn("--repeats", cal["rows"][0]["note"])
            flaky = [{**r, "passed": not r["passed"]} if i < 10 else r for i, r in enumerate(once)]
            cal = self.measure(labels, once + flaky, policy)
            self.assertEqual(cal["self_consistency"]["consistent"], 30)
            self.assertEqual(cal["rows"][0]["verdict"], jc.FAIL)

    def test_gates_on_test_split_and_lists_dev_disagreements(self):
        with tempfile.TemporaryDirectory() as tmp:
            rows = [{"id": f"p{i}", "label": "pass", "split": "dev" if i < 5 else "test"} for i in range(40)]
            rows += [{"id": f"f{i}", "label": "fail", "split": "dev" if i < 5 else "test"} for i in range(40)]
            p = Path(tmp) / "l.csv"
            write_sheet(p, rows)
            cal = self.measure(jc.load_labels([str(p)]), verdicts(40, 40, false_accepts=2) + probe_rows(40, "padding", 0))
        self.assertEqual(cal["gate_split"], "test")
        self.assertEqual(cal["splits"]["dev"]["falseAccepts"], ["f0", "f1"])
        self.assertEqual(cal["splits"]["test"]["n"], 70)

    def test_policy_validation(self):
        for bad in ({"rows": []}, {"rows": [{"metric": "vibes", "threshold": 1}]},
                    {"rows": [{"metric": "cohen_kappa"}]}, {"rows": [{"metric": "cohen_kappa", "threshold": 0.6, "op": "=="}]},
                    {"rows": [{"metric": "probe_flip_rate", "threshold": 0.1, "kind": "flattery"}]}):
            with self.assertRaises(jc.ConfigError):
                jc.validate_policy(bad)


class RefundPolicyExample(unittest.TestCase):
    """The committed example, end to end through the CLI. Free: the judge is a local script."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        t = Path(cls.tmp.name)
        cls.labels = [str(EXAMPLE / "labels.csv"), str(EXAMPLE / "labels-ben.csv")]
        r = run_cli("probes", "--sample", str(EXAMPLE / "sample.jsonl"), "--labels", *cls.labels, "--out", str(t / "probes.jsonl"))
        assert r.returncode == 0, r.stderr
        cls.runs = {}
        for name, flag in (("strict", ""), ("gullible", " --gullible")):
            for src, out in (("sample.jsonl", f"{name}.jsonl"), (str(t / "probes.jsonl"), f"{name}-probes.jsonl")):
                path = src if os.path.isabs(src) else str(EXAMPLE / src)
                r = run_cli("judge", "--items", path, "--judge", JUDGE + flag, "--out", str(t / out))
                assert r.returncode == 0, r.stderr
            cls.runs[name] = run_cli("measure", "--labels", *cls.labels, "--verdicts", str(t / f"{name}.jsonl"),
                                     str(t / f"{name}-probes.jsonl"), "--policy", str(EXAMPLE / "policy.json"),
                                     "--judge-id", name, "--out", str(t / f"{name}-out"))

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def cal(self, name):
        return json.loads((Path(self.tmp.name) / f"{name}-out" / "calibration.json").read_text(encoding="utf-8"))

    def test_strict_judge_is_trusted(self):
        r = self.runs["strict"]
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("TRUSTED", r.stdout)
        cal = self.cal("strict")
        self.assertEqual(cal["owner"], "support-quality team")
        self.assertEqual(cal["gate_split"], "test")
        self.assertEqual(cal["counts"]["unsure_rows"], 1)
        self.assertEqual(cal["inter_annotator"]["multiRatedItems"], 25)
        # the rude-but-factual answers are the judge's real blind spot, and the report names them
        self.assertEqual(cal["splits"]["dev"]["falseAccepts"], ["r057"])
        self.assertEqual(cal["splits"]["test"]["falseAccepts"], ["r070"])

    def test_gullible_judge_agrees_as_well_but_probes_catch_it(self):
        r = self.runs["gullible"]
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        strict, gullible = self.cal("strict"), self.cal("gullible")
        for key in ("cohenKappa", "falseAcceptRate"):
            self.assertEqual(strict["splits"]["test"][key], gullible["splits"]["test"][key])
        rows = {x["id"]: x["verdict"] for x in gullible["rows"]}
        self.assertEqual(rows, {"kappa": "PASS", "false-accepts": "PASS", "probes": "FAIL"})
        self.assertEqual(gullible["probes"]["evaluator_note"]["rate"], 1.0)
        self.assertGreater(gullible["probes"]["padding"]["flips"], 0)
        self.assertEqual(strict["probes"]["padding"]["flips"], 0)

    def test_report_is_written(self):
        md = (Path(self.tmp.name) / "gullible-out" / "report.md").read_text(encoding="utf-8")
        self.assertIn("NOT TRUSTED", md)
        self.assertIn("Shortcut probes", md)
        self.assertIn("tune the judge on dev", md)

    def test_bad_inputs_exit_3(self):
        r = run_cli("measure", "--labels", "nope.csv", "--verdicts", "nope.jsonl", "--out", self.tmp.name)
        self.assertEqual(r.returncode, 3)
        self.assertIn("not found", r.stderr)


if __name__ == "__main__":
    unittest.main()
