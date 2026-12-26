"""Offline comparison of the Blood arithmetic/selection core with this checkout.

Only main() builds or runs Blood. Importing this module is safe without Blood.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import random
import subprocess
import sys
import tempfile

package_dir = Path(__file__).resolve().parent
repo_root = package_dir.parents[2]
# The provided venv may have an editable install pointing at another worktree.
sys.path.insert(0, str(repo_root / "src"))
from llm_router import config, quota_service, scheduler, selection  # noqa: E402

absolute_tolerance = 1e-10
relative_tolerance = 1e-10
now = datetime(2026, 12, 12, 12, tzinfo=timezone.utc)


@dataclass
class Scenario:
    name: str
    policy: dict
    evidences: dict


def scenario(name, specs, *, fallback=False, reset_hours=48):
    """Build synthetic policies/evidence without consulting user state."""
    policy = {
        "worker_order": [], "quota": {}, "run_task": {"commands": {}},
        "scheduler": {"capabilities": {}}, "unmetered_workers": [],
        "ineligible": {}, "never": [],
        "allocation": {"reset_rule": {
            "name": "recommend_before_expiry", "within_hours": reset_hours,
        }},
    }
    evidences = {}
    for index, spec in enumerate(specs):
        worker = spec.get("name", f"worker-{index}")
        policy["worker_order"].append(worker)
        policy["scheduler"]["capabilities"][worker] = {"code": spec.get("cap", 1.0)}
        if spec.get("unlisted_kind"):
            policy["scheduler"]["capabilities"][worker] = {"docs": 1.0}
        if spec.get("unlisted_worker"):
            del policy["scheduler"]["capabilities"][worker]
        if spec.get("unmetered"):
            policy["unmetered_workers"].append(worker)
        elif not spec.get("no_quota"):
            policy["quota"][worker] = {
                "usage_threshold_percent": spec.get("limit", 80.0),
                "max_age_seconds": spec.get("max_age", 1800),
            }
        if spec.get("ineligible"):
            policy["ineligible"][worker] = "synthetic exclusion"
        if spec.get("blocked"):
            policy["never"].append(worker)
        if spec.get("missing"):
            continue
        reading = {
            "percent_used": spec.get("used", 40.0),
            "observed_at": (now - timedelta(seconds=spec.get("age", 60))).isoformat(),
            "expires_at": (now + timedelta(seconds=spec.get("expires", 600))).isoformat(),
        }
        if "reset_hours" in spec:
            reading["reset_at"] = (now + timedelta(hours=spec["reset_hours"])).isoformat()
        windows = {"primary": reading}
        required = ["primary"]
        if "weekly_used" in spec:
            weekly = dict(reading, percent_used=spec["weekly_used"])
            weekly.pop("reset_at", None)
            if spec.get("week_days") is not None:
                weekly["reset_at"] = (now + timedelta(days=spec["week_days"])).isoformat()
            if spec.get("bad_week_reset"):
                weekly["reset_at"] = "invalid timestamp"
            if spec.get("missing_week_usage"):
                weekly.pop("percent_used")
            windows["weekly"] = weekly
            if spec.get("weekly_required", True):
                required.append("weekly")
        if "monthly_hours" in spec:
            windows["monthly"] = dict(
                reading, reset_at=(now + timedelta(hours=spec["monthly_hours"])).isoformat())
            required.append("monthly")
        if spec.get("incomplete"):
            required.append("absent")
        evidences[worker] = {"source_worker": worker, "required_windows": required, "windows": windows}
    if fallback:
        policy["worker_order"].append(scheduler.FALLBACK)
    return Scenario(name, policy, evidences)


def cases():
    """Named regressions plus a repeatable finite-value cross-product sample."""
    result = []
    for value in (-2.0, -1e-12, 0.0, 1e-12, 0.5, 1.0, 1.0 + 1e-12, 2.0, "invalid", True):
        result.append(scenario(f"capability-{value}", [{"cap": value}], fallback=True))
    for limit in (-80.0, 0.0, 1e-9, 40.0, 80.0, 100.0, 120.0):
        for used in (0.0, 40.0, 80.0, 99.0, 100.0):
            result.append(scenario(f"headroom-{limit}-{used}", [{"limit": limit, "used": used}]))
    special = [
        ("missing-evidence", {"missing": True}),
        ("stale-age", {"age": 1801}),
        ("age-boundary", {"age": 1800}),
        ("expired-evidence", {"expires": 0}),
        ("future-evidence", {"age": -60}),
        ("incomplete-evidence", {"incomplete": True}),
        ("exhausted-evidence", {"used": 100}),
        ("invalid-percent", {"used": -1}),
        ("reset-passed", {"reset_hours": -1}),
        ("reset-now", {"reset_hours": 0}),
        ("unmetered", {"unmetered": True, "missing": True}),
        ("no-quota", {"no_quota": True}),
        ("unlisted-kind", {"unlisted_kind": True}),
        ("unlisted-worker", {"unlisted_worker": True}),
    ]
    for name, spec in special:
        result.append(scenario(name, [spec], fallback=True))
    for days in (None, -1.0, 0.0, 0.01, 1.0, 3.5, 7.0, 14.0):
        for used in (0.0, 40.0, 100.0, 120.0):
            result.append(scenario(f"pace-{days}-{used}", [{
                "used": 0, "weekly_used": used, "week_days": days, "weekly_required": False,
            }]))
    for flag in ("bad_week_reset", "missing_week_usage"):
        result.append(scenario(flag, [{"weekly_used": 40, "week_days": 2,
                                       "weekly_required": False, flag: True}]))
    result.extend([
        scenario("stable-score-tie", [{}, {}], fallback=True),
        scenario("higher-score", [{"cap": 0.2}, {"cap": 0.8}]),
        scenario("all-zero-fallback", [{"cap": 0}, {"limit": 0}], fallback=True),
        scenario("all-zero-no-fallback", [{"cap": 0}, {"limit": 0}]),
        scenario("empty-fallback", [], fallback=True),
        scenario("empty-no-fallback", []),
        scenario("earliest-before-score", [{"reset_hours": 24}, {"cap": 0.1, "reset_hours": 1}]),
        scenario("deadline-score-tiebreak", [{"cap": 0.1, "reset_hours": 1}, {"reset_hours": 1}]),
        scenario("deadline-stable-tie", [{"reset_hours": 1}, {"reset_hours": 1}]),
        scenario("deadline-beats-ordinary", [{}, {"cap": 0.1, "reset_hours": 1}]),
        scenario("zero-deadline-ignored", [{"cap": 0, "reset_hours": 1}, {}]),
        scenario("outside-cutoff", [{"reset_hours": 49}, {"cap": 0.9}]),
        scenario("cutoff-boundary", [{"cap": 0.1, "reset_hours": 48}, {}]),
        scenario("rule-disabled", [{"cap": 0.1, "reset_hours": 1}, {}], reset_hours=0),
        scenario("monthly-deadline", [{"monthly_hours": 1}, {"reset_hours": 2}]),
        scenario("weekly-deadline", [{"weekly_used": 10, "week_days": 0.1}, {"reset_hours": 1}]),
        scenario("pool-exclusions", [{"ineligible": True}, {"blocked": True}, {"cap": 0.2}]),
    ])
    for exclusion in ("ineligible", "never"):
        item = scenario(f"fallback-{exclusion}", [{"cap": 0}], fallback=True)
        if exclusion == "ineligible":
            item.policy[exclusion][scheduler.FALLBACK] = "paused"
        else:
            item.policy[exclusion].append(scheduler.FALLBACK)
        result.append(item)
    rng = random.Random(547)
    for index in range(256):
        specs = [{
            "cap": rng.choice([-0.5, 0, 0.2, 0.75, 1, 1.5]),
            "used": rng.choice([0, 10, 40, 79, 80, 99, 100]),
            "limit": rng.choice([-1, 0, 40, 80, 100]),
            "weekly_used": rng.choice([0, 40, 70, 100]),
            "week_days": rng.choice([-1, 0, 0.1, 1, 3.5, 7, 14]),
            "weekly_required": rng.choice([False, True]),
            "age": rng.choice([60, 1801]),
            "reset_hours": rng.choice([-1, 1, 2, 24, 49]),
        } for _ in range(rng.randrange(1, 5))]
        result.append(scenario(f"seed-547-{index}", specs, fallback=bool(index % 2)))
    return result


def resolved_input(item):
    """Resolve policy/evidence/time with original helpers, leaving arithmetic to Blood."""
    policy = item.policy
    workers = []
    for worker in scheduler.pool(policy):
        evidence = item.evidences.get(worker)
        cap = scheduler.capability(policy, worker, "code")
        # Preserve raw explicit numeric policy values to exercise Blood's clamp.
        table = (policy.get("scheduler") or {}).get("capabilities") or {}
        if worker in table and not (policy["scheduler"].get("adaptive") or {}).get("enabled"):
            raw = (table[worker] or {}).get("code", 0)
            cap = float(raw) if type(raw) in (int, float) else 0.0
        quota = config.quota_cfg(policy, worker)
        available = quota is not None and (
            selection.evidence_reason(worker, evidence, now) == "quota_available"
        )
        if available:
            available = not quota_service.over_max_age(
                evidence, now, quota_service.max_age_seconds(policy, worker))
        if available:
            available = all(
                row.get("reset_at") is None or selection._timestamp(row["reset_at"]) > now
                for row in (evidence["windows"][name] for name in evidence["required_windows"]))
        used = max(evidence["windows"][name]["percent_used"]
                   for name in evidence["required_windows"]) if available else 0.0
        reading = ((evidence or {}).get("windows") or {}).get("weekly")
        known, fraction, weekly_used = False, 0.0, 0.0
        if isinstance(reading, dict) and reading.get("reset_at") is not None and "percent_used" in reading:
            try:
                fraction = (selection._timestamp(reading["reset_at"]) - now) / scheduler.WEEK
                known, weekly_used = True, reading["percent_used"]
            except selection.SelectionError:
                pass
        deadline = None
        if available and quota is not None:
            deadline = selection.refill_deadline(
                ((name, evidence["windows"][name]) for name in evidence["required_windows"]),
                now, (policy.get("allocation") or {}).get("reset_rule"))
        workers.append({
            "name": worker, "capability": cap,
            "unmetered": quota is None and worker in policy.get("unmetered_workers", []),
            "available": available, "limit": (quota or {}).get("usage_threshold_percent", 85),
            "used": used, "weekly_known": known, "weekly_used": weekly_used,
            "week_fraction_left": fraction, "has_deadline": deadline is not None,
            "deadline": (deadline - now).total_seconds() if deadline is not None else 0.0,
        })
    fallback = scheduler.FALLBACK
    return {"workers": workers, "fallback_allowed": (
        fallback in policy["worker_order"] and fallback not in policy.get("ineligible", {})
        and not config.blocked_worker(policy, fallback))}


def reference(item):
    """The expected scores and choice always come from scheduler.assign, not a clone."""
    result = scheduler.assign(item.policy, "code", item.evidences, now)
    return {
        "worker": result["worker"] or "", "reason": result["reason"],
        "scores": [{"worker": worker, **{key: row[key] for key in (
            "capability", "headroom", "pace", "score")}} for worker, row in result["scores"].items()],
    }


def run_blood(inputs, executable, *, runner=subprocess.run):
    """One JSON request/response; injectable runner permits Blood-free CI tests."""
    completed = runner([str(executable)], input=json.dumps(inputs, allow_nan=False),
                       text=True, capture_output=True, check=True, timeout=60)
    results = json.loads(completed.stdout)
    if not isinstance(results, list) or len(results) != len(inputs):
        raise ValueError("Blood response must contain exactly one result per case")
    return results


def compare(items, actual):
    """Count differing cases; selection/order exact, finite floats within 1e-10."""
    if len(items) != len(actual):
        raise ValueError("result count differs from scenario count")
    mismatches = []
    for item, got in zip(items, actual):
        expected = reference(item)
        errors = []
        if set(got) != set(expected):
            errors.append("assignment fields")
        for key in ("worker", "reason"):
            if got.get(key) != expected[key]:
                errors.append(key)
        rows = got.get("scores", [])
        if len(rows) != len(expected["scores"]):
            errors.append("score count")
        for index, (row, want) in enumerate(zip(rows, expected["scores"])):
            if set(row) != set(want) or row.get("worker") != want["worker"]:
                errors.append(f"row {index} fields/order")
            for key in ("capability", "headroom", "pace", "score"):
                value = row.get(key)
                if type(value) not in (int, float) or not math.isfinite(value) or not math.isclose(
                    value, want[key], abs_tol=absolute_tolerance, rel_tol=relative_tolerance,
                ):
                    errors.append(f"row {index} {key}")
        if errors:
            mismatches.append({"case": item.name, "differences": errors})
    return mismatches


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--blood", default="blood", help="Blood v0.0.23 executable")
    parser.add_argument("--executable", type=Path, help="use an already built scorer")
    args = parser.parse_args(argv)
    items = cases()
    inputs = [resolved_input(item) for item in items]
    if args.executable:
        actual = run_blood(inputs, args.executable.resolve())
    else:
        # All store/build artifacts stay inside the allowed experimental subtree.
        artifact_dir = package_dir / ".blood"
        artifact_dir.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="differential-", dir=artifact_dir) as temporary:
            executable = Path(temporary) / "scorer"
            subprocess.run([args.blood, "--db", str(artifact_dir / "store"),
                            "build", "routing_scorer.main", "-o", str(executable)],
                           cwd=package_dir, check=True, timeout=180)
            actual = run_blood(inputs, executable)
    mismatches = compare(items, actual)
    print(json.dumps({"cases": len(items), "mismatches": len(mismatches),
                      "absolute_tolerance": absolute_tolerance, "relative_tolerance": relative_tolerance,
                      "details": mismatches}, sort_keys=True))
    return 1 if mismatches else 0


if __name__ == "__main__":
    raise SystemExit(main())
