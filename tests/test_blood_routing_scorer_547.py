"""Blood-independent CI coverage of the U547 adapter and Python oracle."""
import copy
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock


module_path = (Path(__file__).resolve().parents[1] / "experimental" / "blood"
               / "routing_scorer" / "differential.py")
spec = importlib.util.spec_from_file_location("blood_differential_547", module_path)
harness = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = harness
spec.loader.exec_module(harness)


class BloodRoutingScorer547Tests(unittest.TestCase):
    def test_reference_comes_from_this_checkout(self):
        self.assertEqual(Path(harness.scheduler.__file__).resolve().parents[2], harness.repo_root)

    def test_reference_uses_original_product_and_pace(self):
        case = harness.scenario("product", [{"cap": 0.5, "used": 40,
                                           "weekly_used": 40, "week_days": 3.5}])
        result = harness.reference(case)
        row = result["scores"][0]
        self.assertEqual(result["worker"], "worker-0")
        self.assertEqual(row["capability"], 0.5)
        self.assertEqual(row["headroom"], 0.5)
        self.assertAlmostEqual(row["pace"], 1.2)
        self.assertAlmostEqual(row["score"], 0.3)

    def test_adapter_preserves_raw_capability_for_blood_clamp(self):
        for raw, expected in ((-1, 0), (2, 1), (True, 0), ("invalid", 0)):
            with self.subTest(raw=raw):
                case = harness.scenario("clamp", [{"cap": raw}])
                self.assertEqual(harness.reference(case)["scores"][0]["capability"], expected)
                resolved = harness.resolved_input(case)["workers"][0]
                self.assertEqual(resolved["capability"], float(raw) if type(raw) is int else 0.0)

    def test_unavailable_evidence_is_resolved_before_arithmetic(self):
        for spec in ({"missing": True}, {"age": 1801}, {"expires": 0}, {"used": 100},
                     {"incomplete": True}, {"reset_hours": -1}, {"reset_hours": 0}):
            with self.subTest(spec=spec):
                case = harness.scenario("unavailable", [spec], fallback=True)
                self.assertFalse(harness.resolved_input(case)["workers"][0]["available"])
                self.assertEqual(harness.reference(case)["worker"], "grok-bot")

    def test_limits_and_unmetered_boundary(self):
        for limit in (-1, 0):
            case = harness.scenario("limit", [{"limit": limit, "used": 0}])
            self.assertEqual(harness.resolved_input(case)["workers"][0]["limit"], limit)
            self.assertEqual(harness.reference(case)["scores"][0]["headroom"], 0)
        case = harness.scenario("unmetered", [{"unmetered": True, "missing": True}])
        self.assertTrue(harness.resolved_input(case)["workers"][0]["unmetered"])
        self.assertEqual(harness.reference(case)["scores"][0]["headroom"], 1)

    def test_week_fraction_and_default_pace_boundary(self):
        for days, pace in ((-1, 1), (0, 1), (3.5, 1.2), (1, 2), (14, 0.6)):
            with self.subTest(days=days):
                case = harness.scenario("week", [{"weekly_used": 40, "week_days": days,
                                                 "weekly_required": False}])
                resolved = harness.resolved_input(case)["workers"][0]
                self.assertTrue(resolved["weekly_known"])
                self.assertAlmostEqual(resolved["week_fraction_left"], days / 7)
                self.assertAlmostEqual(harness.reference(case)["scores"][0]["pace"], pace)

    def test_fresh_evidence_without_quota_cannot_authorize_headroom(self):
        for fallback in (False, True):
            with self.subTest(fallback=fallback):
                case = harness.scenario("no-quota", [{"no_quota": True}], fallback=fallback)
                resolved = harness.resolved_input(case)["workers"][0]
                self.assertFalse(resolved["available"])
                self.assertFalse(resolved["unmetered"])
                result = harness.reference(case)
                self.assertEqual(result["scores"][0]["headroom"], 0)
                self.assertEqual(result["scores"][0]["score"], 0)
                self.assertEqual(result["worker"], "grok-bot" if fallback else "")

    def test_deadlines_use_original_rule_and_choose_before_score(self):
        case = harness.scenario("expiry", [{"reset_hours": 2}, {"cap": 0.1, "reset_hours": 1}])
        resolved = harness.resolved_input(case)
        self.assertEqual([row["deadline"] for row in resolved["workers"]], [7200, 3600])
        self.assertTrue(all(row["has_deadline"] for row in resolved["workers"]))
        self.assertEqual(harness.reference(case)["worker"], "worker-1")
        self.assertEqual(harness.reference(case)["reason"], "expiring_allowance")
        case.policy["allocation"]["reset_rule"]["within_hours"] = 0
        self.assertFalse(any(row["has_deadline"] for row in harness.resolved_input(case)["workers"]))
        self.assertEqual(harness.reference(case)["worker"], "worker-0")

    def test_pool_order_and_fallback_eligibility(self):
        case = harness.scenario("pool", [{"ineligible": True}, {}, {}], fallback=True)
        self.assertEqual([row["name"] for row in harness.resolved_input(case)["workers"]],
                         ["worker-1", "worker-2"])
        self.assertEqual(harness.reference(case)["worker"], "worker-1")
        case.policy["ineligible"]["grok-bot"] = "paused"
        self.assertFalse(harness.resolved_input(case)["fallback_allowed"])
        self.assertEqual(harness.reference(harness.scenario("empty", []))["worker"], "")

    def test_transport_serializes_inputs_and_uses_injected_runner(self):
        case = harness.scenario("transport", [{}])
        inputs = [harness.resolved_input(case)]
        expected = [harness.reference(case)]
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, json.dumps(expected), ""))
        self.assertEqual(harness.run_blood(inputs, "/synthetic/scorer", runner=runner), expected)
        args, kwargs = runner.call_args
        self.assertEqual(args[0], ["/synthetic/scorer"])
        self.assertEqual(json.loads(kwargs["input"]), inputs)
        self.assertTrue(kwargs["check"])
        self.assertEqual(kwargs["timeout"], 60)

    def test_transport_rejects_bad_count_and_propagates_program_failure(self):
        for output in ("[]", "{}", "invalid json"):
            runner = Mock(return_value=subprocess.CompletedProcess([], 0, output, ""))
            with self.assertRaises(ValueError):
                harness.run_blood([{}], "synthetic", runner=runner)
        runner = Mock(side_effect=subprocess.CalledProcessError(1, "synthetic"))
        with self.assertRaises(subprocess.CalledProcessError):
            harness.run_blood([], "synthetic", runner=runner)

    def test_comparison_checks_selection_order_factors_and_tolerance(self):
        case = harness.scenario("comparison", [{}, {}])
        expected = harness.reference(case)
        near = copy.deepcopy(expected)
        near["scores"][0]["score"] += 1e-12
        self.assertEqual(harness.compare([case], [near]), [])
        for change in ("worker", "order", "score", "nan", "missing"):
            with self.subTest(change=change):
                changed = copy.deepcopy(expected)
                if change == "worker":
                    changed["worker"] = "worker-1"
                elif change == "order":
                    changed["scores"].reverse()
                elif change == "missing":
                    changed["scores"][0].pop("pace")
                else:
                    changed["scores"][0]["score"] = float("nan") if change == "nan" else 0.9
                self.assertEqual(len(harness.compare([case], [changed])), 1)
        with self.assertRaises(ValueError):
            harness.compare([case], [])

    def test_corpus_is_deterministic_serializable_and_reference_only(self):
        items = harness.cases()
        self.assertGreater(len(items), 300)
        self.assertEqual(len({case.name for case in items}), len(items))
        inputs = [harness.resolved_input(case) for case in items]
        self.assertEqual(inputs, [harness.resolved_input(case) for case in harness.cases()])
        self.assertEqual(json.loads(json.dumps(inputs, allow_nan=False)), inputs)
        self.assertEqual(harness.compare(items, [harness.reference(case) for case in items]), [])


if __name__ == "__main__":
    unittest.main()
