"""U512: offline Pareto quality/cost frontier with seeded bootstrap (#512).

Fixed synthetic fixture only; no network, no workers, no model calls.
"""

from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

from llm_router import eval_pareto as ep

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "eval_pareto_512.json"


def _load() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


class FrontierTests(unittest.TestCase):
    def setUp(self) -> None:
        self.report = ep.build_report(_load(), seed=7, resamples=500)

    def test_frontier_excludes_dominated_and_is_cost_ordered(self) -> None:
        names = [row["name"] for row in self.report["frontier"]]
        self.assertEqual(names, ["cheap", "baseline", "noisy", "premium"])
        self.assertNotIn("dominated", names)
        dom = {r["name"]: r for r in self.report["configs"]}["dominated"]
        self.assertFalse(dom["on_frontier"])
        self.assertEqual(dom["dominated_by"], ["baseline", "cheap", "noisy"])

    def test_tradeoff_candidates_stay_unlike_single_axis_winner(self) -> None:
        self.assertEqual(self.report["single_axis_winner"], "premium")
        names = {row["name"] for row in self.report["frontier"]}
        # cheap: worse quality, clearly cheaper; premium: better, costlier.
        self.assertIn("cheap", names)
        self.assertIn("premium", names)

    def test_ties_are_deterministic(self) -> None:
        data = {"baseline": "mid", "configs": [
            {"name": "zeta", "runs": [{"quality": 0.5, "cost": 10}]},
            {"name": "alpha", "runs": [{"quality": 0.5, "cost": 10}]},
            {"name": "mid", "runs": [{"quality": 0.5, "cost": 12}]},
        ]}
        rev = {"baseline": "mid", "configs": list(reversed(data["configs"]))}
        a = ep.build_report(data, seed=1, resamples=10)
        b = ep.build_report(rev, seed=1, resamples=10)
        self.assertEqual([r["name"] for r in a["frontier"]], ["alpha", "zeta"])
        self.assertEqual(ep.render_json(a), ep.render_json(b))

    def test_tokens_metric(self) -> None:
        data = {"configs": [
            {"name": "a", "runs": [{"quality": 0.9, "tokens": 100}]},
            {"name": "b", "runs": [{"quality": 0.8, "tokens": 200}]},
        ]}
        rep = ep.build_report(data, seed=1, resamples=10, cost_key="tokens")
        self.assertEqual([r["name"] for r in rep["frontier"]], ["a"])
        self.assertEqual(rep["cost_key"], "tokens")


class BootstrapTests(unittest.TestCase):
    def test_same_seed_is_byte_identical(self) -> None:
        a = ep.build_report(_load(), seed=42, resamples=300)
        b = ep.build_report(_load(), seed=42, resamples=300)
        self.assertEqual(ep.render_json(a), ep.render_json(b))
        self.assertEqual(ep.render_markdown(a), ep.render_markdown(b))
        self.assertEqual(a["bootstrap"], {"seed": 42, "resamples": 300, "confidence": 0.95})

    def test_noise_vs_credible(self) -> None:
        rep = ep.build_report(_load(), seed=7, resamples=1000)
        cmp = {c["name"]: c for c in rep["comparisons"]}
        self.assertEqual(rep["baseline"], "baseline")
        self.assertNotIn("baseline", cmp)
        self.assertEqual(cmp["noisy"]["quality"]["verdict"], "noise")
        self.assertEqual(cmp["noisy"]["cost"]["verdict"], "credible")
        self.assertEqual(cmp["noisy"]["cost"]["direction"], "worse")
        self.assertEqual(cmp["cheap"]["cost"]["verdict"], "credible")
        self.assertEqual(cmp["cheap"]["cost"]["direction"], "better")
        self.assertEqual(cmp["premium"]["quality"]["direction"], "better")
        self.assertEqual(cmp["premium"]["quality"]["verdict"], "credible")
        self.assertFalse(cmp["noisy"]["credible_progress"])
        self.assertTrue(cmp["cheap"]["credible_progress"])

    def test_seed_and_resamples_required_and_valid(self) -> None:
        for kwargs in ({"seed": None, "resamples": 10}, {"seed": 1, "resamples": 0},
                       {"seed": True, "resamples": 10}, {"seed": 1, "resamples": 2.5}):
            with self.assertRaises(ep.ParetoInputError):
                ep.build_report(_load(), **kwargs)


class PreferenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.report = ep.build_report(_load(), seed=7, resamples=200,
                                      quality_floor=0.8, cost_budget=1500)

    def test_cheapest_meeting_floor(self) -> None:
        pick = self.report["preference"]["cheapest_meeting_quality_floor"]
        self.assertEqual(pick["picked"], "baseline")

    def test_best_quality_within_budget(self) -> None:
        pick = self.report["preference"]["best_quality_within_cost_budget"]
        self.assertEqual(pick["picked"], "noisy")

    def test_none_qualifies_is_explicit(self) -> None:
        frontier = self.report["frontier"]
        a = ep.pick_cheapest_meeting_floor(frontier, 0.99)
        b = ep.pick_best_within_budget(frontier, 100)
        self.assertIsNone(a["picked"])
        self.assertIsNone(b["picked"])
        self.assertIn("no frontier config", a["reason"])
        self.assertIn("no frontier config", b["reason"])
        md = ep.render_markdown(ep.build_report(_load(), seed=7, resamples=50,
                                                quality_floor=0.99))
        self.assertIn("no frontier config", md)


class FailClosedTests(unittest.TestCase):
    def _bad(self, data) -> None:
        with self.assertRaises(ep.ParetoInputError):
            ep.build_report(data, seed=1, resamples=10)

    def test_malformed_inputs(self) -> None:
        good = _load()
        self._bad(None)
        self._bad([])
        self._bad({})
        self._bad({"configs": []})
        for mutate in (
            lambda d: d["configs"][0].__setitem__("runs", []),
            lambda d: d["configs"][0].pop("runs"),
            lambda d: d["configs"][0]["runs"][0].__setitem__("quality", "high"),
            lambda d: d["configs"][0]["runs"][0].__setitem__("cost", None),
            lambda d: d["configs"][0]["runs"][0].__setitem__("cost", float("nan")),
            lambda d: d["configs"][0]["runs"][0].__setitem__("quality", True),
            lambda d: d["configs"][0]["runs"][0].pop("cost"),
            lambda d: d["configs"][1].__setitem__("name", "baseline"),
            lambda d: d["configs"][0].__setitem__("name", ""),
            lambda d: d.__setitem__("baseline", "missing"),
        ):
            data = copy.deepcopy(good)
            mutate(data)
            self._bad(data)

    def test_cli_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = os.path.join(tmp, "bad.json")
            Path(bad).write_text("{not json", encoding="utf-8")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = ep.main([bad, "--seed", "1", "--resamples", "10"])
            self.assertEqual(rc, 2)
            self.assertIn("error", err.getvalue())
            missing = os.path.join(tmp, "nope.json")
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(ep.main([missing, "--seed", "1", "--resamples", "10"]), 2)

    def test_cli_writes_json_and_markdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = ep.main([str(FIXTURE), "--seed", "7", "--resamples", "50",
                              "--out-dir", tmp])
            self.assertEqual(rc, 0)
            rep = json.loads(Path(tmp, "pareto.json").read_text(encoding="utf-8"))
            self.assertEqual(rep["frontier"][0]["name"], "cheap")
            self.assertIn("| cheap |", Path(tmp, "pareto.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
