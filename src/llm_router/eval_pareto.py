"""Offline Pareto quality/cost frontier over recorded eval results (#512).

Read-only: takes recorded per-config eval runs, never calls a model, never
changes routing, and does not touch the A/B adoption gate in
``eval_harness``/``eval_score``.

Input JSON::

    {"baseline": "base",                     # optional, default: first config
     "configs": [{"name": "base",
                  "runs": [{"quality": 0.8, "cost": 1000}, ...]}, ...]}

Quality is higher-is-better; cost (or ``tokens`` via ``cost_key``) is
lower-is-better. The frontier is computed on per-config means. A seeded
bootstrap over the repeated runs labels each config-vs-baseline difference as
``credible`` or ``noise``. Every input error raises ``ParetoInputError``.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import sys
from pathlib import Path
from typing import Any

DEFAULT_CONFIDENCE = 0.95
_ROUND = 6


class ParetoInputError(ValueError):
    """Missing, empty or malformed Pareto input. Always fail closed."""


def _num(value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ParetoInputError(f"{where} must be a number, got {type(value).__name__}")
    out = float(value)
    if not math.isfinite(out):
        raise ParetoInputError(f"{where} must be finite")
    return out


def _r(x: float) -> float:
    return round(x, _ROUND) + 0.0


def _mean(xs: list[float]) -> float:
    return math.fsum(xs) / len(xs)


def load_configs(data: Any, cost_key: str = "cost") -> tuple[list[dict], str]:
    """Validate input and return (configs sorted by name, baseline name)."""
    if not isinstance(data, dict):
        raise ParetoInputError("input must be a JSON object with a 'configs' list")
    configs = data.get("configs")
    if not isinstance(configs, list) or not configs:
        raise ParetoInputError("'configs' must be a non-empty list")
    out: list[dict] = []
    seen: set[str] = set()
    for i, cfg in enumerate(configs):
        if not isinstance(cfg, dict):
            raise ParetoInputError(f"configs[{i}] must be an object")
        name = cfg.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ParetoInputError(f"configs[{i}].name must be a non-empty string")
        if name in seen:
            raise ParetoInputError(f"duplicate config name {name!r}")
        seen.add(name)
        runs = cfg.get("runs")
        if not isinstance(runs, list) or not runs:
            raise ParetoInputError(f"config {name!r} has no runs")
        qs: list[float] = []
        cs: list[float] = []
        for j, run in enumerate(runs):
            if not isinstance(run, dict):
                raise ParetoInputError(f"config {name!r} runs[{j}] must be an object")
            if "quality" not in run or cost_key not in run:
                raise ParetoInputError(
                    f"config {name!r} runs[{j}] needs 'quality' and {cost_key!r}")
            qs.append(_num(run["quality"], f"config {name!r} runs[{j}].quality"))
            cs.append(_num(run[cost_key], f"config {name!r} runs[{j}].{cost_key}"))
        out.append({"name": name, "quality_runs": qs, "cost_runs": cs,
                    "quality": _mean(qs), "cost": _mean(cs)})
    baseline = data.get("baseline", configs[0]["name"])
    if baseline not in seen:
        raise ParetoInputError(f"baseline {baseline!r} is not a config name")
    out.sort(key=lambda c: c["name"])
    return out, baseline


def dominates(a: dict, b: dict) -> bool:
    """True if a is at least as good on both axes and strictly better on one."""
    return (a["quality"] >= b["quality"] and a["cost"] <= b["cost"]
            and (a["quality"] > b["quality"] or a["cost"] < b["cost"]))


def _frontier_key(c: dict) -> tuple:
    return (c["cost"], -c["quality"], c["name"])


def pick_cheapest_meeting_floor(frontier: list[dict], quality_floor: float) -> dict:
    floor = _num(quality_floor, "quality_floor")
    ok = [c for c in frontier if c["quality"] >= floor]
    if not ok:
        return {"picked": None, "quality_floor": floor,
                "reason": f"no frontier config meets quality floor {floor}"}
    best = min(ok, key=lambda c: (c["cost"], -c["quality"], c["name"]))
    return {"picked": best["name"], "quality_floor": floor,
            "reason": "cheapest frontier config meeting the quality floor"}


def pick_best_within_budget(frontier: list[dict], cost_budget: float) -> dict:
    budget = _num(cost_budget, "cost_budget")
    ok = [c for c in frontier if c["cost"] <= budget]
    if not ok:
        return {"picked": None, "cost_budget": budget,
                "reason": f"no frontier config fits cost budget {budget}"}
    best = min(ok, key=lambda c: (-c["quality"], c["cost"], c["name"]))
    return {"picked": best["name"], "cost_budget": budget,
            "reason": "best-quality frontier config within the cost budget"}


def _bootstrap_axis(rng: random.Random, cand: list[float], base: list[float],
                    resamples: int, higher_better: bool, confidence: float) -> dict:
    diff = _mean(cand) - _mean(base)
    better = 0
    worse = 0
    for _ in range(resamples):
        d = (_mean([rng.choice(cand) for _ in cand])
             - _mean([rng.choice(base) for _ in base]))
        if not higher_better:
            d = -d
        if d > 0:
            better += 1
        elif d < 0:
            worse += 1
    signed = diff if higher_better else -diff
    direction = "better" if signed > 0 else "worse" if signed < 0 else "equal"
    share = (better if direction == "better" else worse if direction == "worse" else 0) / resamples
    verdict = "credible" if direction != "equal" and share >= confidence else "noise"
    return {"diff": _r(diff), "direction": direction,
            "consistent_share": _r(share), "verdict": verdict}


def build_report(data: Any, *, seed: Any, resamples: Any, cost_key: str = "cost",
                 confidence: float = DEFAULT_CONFIDENCE,
                 quality_floor: float | None = None,
                 cost_budget: float | None = None) -> dict:
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ParetoInputError("seed must be an explicit integer")
    if isinstance(resamples, bool) or not isinstance(resamples, int) or resamples < 1:
        raise ParetoInputError("resamples must be an integer >= 1")
    conf = _num(confidence, "confidence")
    if not 0.5 < conf < 1:
        raise ParetoInputError("confidence must be in (0.5, 1)")
    if not isinstance(cost_key, str) or not cost_key:
        raise ParetoInputError("cost_key must be a non-empty string")

    configs, baseline = load_configs(data, cost_key)
    rows = []
    for c in configs:
        dom_by = sorted(o["name"] for o in configs if o is not c and dominates(o, c))
        rows.append({"name": c["name"], "runs": len(c["quality_runs"]),
                     "quality": _r(c["quality"]), "cost": _r(c["cost"]),
                     "on_frontier": not dom_by, "dominated_by": dom_by})
    frontier = sorted((r for r in rows if r["on_frontier"]), key=_frontier_key)
    winner = min(rows, key=lambda r: (-r["quality"], r["cost"], r["name"]))["name"]

    rng = random.Random(seed)
    base = next(c for c in configs if c["name"] == baseline)
    comparisons = []
    for c in configs:
        if c["name"] == baseline:
            continue
        q = _bootstrap_axis(rng, c["quality_runs"], base["quality_runs"],
                            resamples, True, conf)
        k = _bootstrap_axis(rng, c["cost_runs"], base["cost_runs"],
                            resamples, False, conf)
        progress = any(a["verdict"] == "credible" and a["direction"] == "better"
                       for a in (q, k))
        comparisons.append({"name": c["name"], "quality": q, "cost": k,
                            "credible_progress": progress})

    preference: dict[str, Any] = {}
    if quality_floor is not None:
        preference["cheapest_meeting_quality_floor"] = pick_cheapest_meeting_floor(
            frontier, quality_floor)
    if cost_budget is not None:
        preference["best_quality_within_cost_budget"] = pick_best_within_budget(
            frontier, cost_budget)

    return {"schema": "dlr.eval_pareto.v1", "cost_key": cost_key,
            "baseline": baseline,
            "bootstrap": {"seed": seed, "resamples": resamples, "confidence": conf},
            "configs": rows, "frontier": frontier,
            "single_axis_winner": winner, "comparisons": comparisons,
            "preference": preference}


def render_json(report: dict) -> str:
    return json.dumps(report, sort_keys=True, indent=2) + "\n"


def render_markdown(report: dict) -> str:
    ck = report["cost_key"]
    b = report["bootstrap"]
    lines = ["# Pareto quality/cost report", "",
             f"Baseline: `{report['baseline']}`. Bootstrap seed {b['seed']}, "
             f"{b['resamples']} resamples, confidence {b['confidence']}.", "",
             "## Frontier (quality higher is better, " + ck + " lower is better)", "",
             f"| config | quality | {ck} | runs |", "|---|---|---|---|"]
    for r in report["frontier"]:
        lines.append(f"| {r['name']} | {r['quality']} | {r['cost']} | {r['runs']} |")
    lines += ["", f"Single-axis (quality) winner: `{report['single_axis_winner']}`.", ""]
    off = [r for r in report["configs"] if not r["on_frontier"]]
    if off:
        lines += ["## Dominated", ""]
        for r in off:
            lines.append(f"- `{r['name']}` dominated by "
                         + ", ".join(f"`{n}`" for n in r["dominated_by"]))
        lines.append("")
    lines += ["## Bootstrap vs baseline", "",
              "| config | quality diff | quality verdict | " + ck + " diff | "
              + ck + " verdict | credible progress |",
              "|---|---|---|---|---|---|"]
    for c in report["comparisons"]:
        q, k = c["quality"], c["cost"]
        lines.append(f"| {c['name']} | {q['diff']} | {q['verdict']} ({q['direction']}) | "
                     f"{k['diff']} | {k['verdict']} ({k['direction']}) | "
                     f"{'yes' if c['credible_progress'] else 'no'} |")
    if report["preference"]:
        lines += ["", "## Preference pick", ""]
        for key in sorted(report["preference"]):
            p = report["preference"][key]
            picked = f"`{p['picked']}`" if p["picked"] else "none"
            lines.append(f"- {key}: {picked} ({p['reason']})")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m llm_router.eval_pareto",
                                 description=__doc__.splitlines()[0])
    ap.add_argument("input", help="recorded eval results JSON")
    ap.add_argument("--seed", type=int, required=True)
    ap.add_argument("--resamples", type=int, required=True)
    ap.add_argument("--confidence", type=float, default=DEFAULT_CONFIDENCE)
    ap.add_argument("--cost-key", default="cost", help="'cost' (default) or 'tokens'")
    ap.add_argument("--quality-floor", type=float)
    ap.add_argument("--cost-budget", type=float)
    ap.add_argument("--out-dir", help="write pareto.json and pareto.md here")
    ap.add_argument("--format", choices=("json", "md"), default="json")
    args = ap.parse_args(argv)
    try:
        try:
            data = json.loads(Path(args.input).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ParetoInputError(f"cannot read {args.input}: {exc}") from exc
        report = build_report(data, seed=args.seed, resamples=args.resamples,
                              cost_key=args.cost_key, confidence=args.confidence,
                              quality_floor=args.quality_floor,
                              cost_budget=args.cost_budget)
    except ParetoInputError as exc:
        print(f"eval_pareto error: {exc}", file=sys.stderr)
        return 2
    js, md = render_json(report), render_markdown(report)
    if args.out_dir:
        out = Path(args.out_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / "pareto.json").write_text(js, encoding="utf-8")
        (out / "pareto.md").write_text(md, encoding="utf-8")
    sys.stdout.write(js if args.format == "json" else md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
