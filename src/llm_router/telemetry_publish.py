"""Public telemetry allowlist, fail-closed local publisher, and LaunchAgent template.

This module performs no network requests and never invokes an LLM. Input must use
the metrics.json v1.0 contract; extra fields are discarded at every level.
"""

import argparse
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import plistlib
import re
import sys
import tempfile

from . import security


# Only reviewed public identities may become labels or dictionary keys.
_PUBLIC_WORKERS = {
    "claude": "Claude", "codex": "Codex", "cursor": "Cursor",
    "grok-build": "Grok Build", "grok-bot": "Grok Bot",
    "developer": "Developer", "local": "Local",
}
_PUBLIC_REPOS = frozenset(("dynamic-llm-router", "ovhirup/dynamic-llm-router"))


class PublicSnapshotError(ValueError):
    """A snapshot was refused; messages never contain input values or paths."""


def _object(value):
    if not isinstance(value, dict):
        raise PublicSnapshotError("Invalid metrics object")
    return value


def _list(value):
    if not isinstance(value, list):
        raise PublicSnapshotError("Invalid metrics list")
    return value


def _number(value, *, integer=False, maximum=None, nullable=False):
    if nullable and value is None:
        return None
    if type(value) not in ((int,) if integer else (int, float)):
        raise PublicSnapshotError("Invalid metrics number")
    if value < 0 or (maximum is not None and value > maximum):
        raise PublicSnapshotError("Metrics number outside allowed range")
    if isinstance(value, float) and not math.isfinite(value):
        raise PublicSnapshotError("Non-finite metrics number")
    return value


def _choice(value, choices):
    if not isinstance(value, str) or value not in choices:
        raise PublicSnapshotError("Invalid metrics category")
    return value


def _public_worker_id(value):
    if isinstance(value, str) and value in _PUBLIC_WORKERS:
        return value
    return None


def _timestamp(value, *, nullable=False):
    if nullable and value is None:
        return None
    if not isinstance(value, str):
        raise PublicSnapshotError("Invalid metrics timestamp")
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if timestamp.tzinfo is None:
            raise ValueError
        return timestamp.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    except (ValueError, OverflowError):
        raise PublicSnapshotError("Invalid metrics timestamp") from None


def _worker_shares(value):
    return {worker: _number(share, maximum=100)
            for worker, share in _object(value).items()
            if _public_worker_id(worker) is not None}


def _integer(value, *, nullable=False):
    if nullable and value is None:
        return None
    return _number(value, integer=True)


def _weighted_private_worker_shares(entries):
    """Job-count-weighted worker percentages across private repo rows (not summed pct)."""
    weighted = {}
    total_jobs = 0
    for entry in entries:
        jobs = _number(entry.get("jobs_count"), integer=True)
        total_jobs += jobs
        by_worker = entry.get("by_worker")
        if not isinstance(by_worker, dict):
            continue
        for worker, share in by_worker.items():
            if _public_worker_id(worker) is None:
                continue
            pct = _number(share, maximum=100) if type(share) in (int, float) else None
            if pct is None:
                continue
            weighted[worker] = weighted.get(worker, 0.0) + jobs * pct / 100.0
    total = total_jobs if total_jobs else sum(weighted.values())
    if not total:
        return {}
    result = {worker: round(100.0 * weighted[worker] / total, 6) for worker in sorted(weighted)}
    # Only rounding residue belongs to the final cell. Unknown identities still
    # own their jobs, even though their labels must not reach public output.
    if len(result) > 1 and abs(sum(weighted.values()) - total) < 1e-6:
        last = next(reversed(result))
        result[last] = round(100.0 - sum(v for k, v in result.items() if k != last), 6)
    return result


def sanitize_metrics_for_public(metrics, *, private_repo_label="Private Repos"):
    """Copy v1.0 fields with fixed public identities and anonymous repo totals.

    Unknown visibility is refused rather than assumed public. Unknown fields,
    including idea titles, job metadata, and nested extension data, are omitted.
    Unknown workers are omitted; only explicitly approved public repos are named.
    publish_snapshot scans all surviving strings and keys for explicit private
    terms and secret patterns.
    """
    metrics = _object(metrics)
    if metrics.get("schema_version") != "1.0" or type(metrics.get("refresh_interval_seconds")) is not int or metrics["refresh_interval_seconds"] != 300:
        raise PublicSnapshotError("Unsupported metrics contract")
    score = _object(metrics.get("optimization_score"))
    factors = _object(score.get("factors"))
    workers = []
    for worker in _list(metrics.get("workers")):
        worker = _object(worker)
        worker_id = _public_worker_id(worker.get("id"))
        if worker_id is None:
            continue
        workers.append({
            "id": worker_id,
            "label": _PUBLIC_WORKERS[worker_id],
            **{field: _number(worker.get(field), maximum=100, nullable=True)
               for field in ("used_pct", "remaining_pct")},
            "burn_rate_pct_per_hour": _number(worker.get("burn_rate_pct_per_hour"), nullable=True),
            "reset_at": _timestamp(worker.get("reset_at"), nullable=True),
            "seconds_to_reset": _number(worker.get("seconds_to_reset"), integer=True, nullable=True),
            "status": _choice(worker.get("status"), ("active", "idle", "stale", "exhausted")),
            "active_jobs": _number(worker.get("active_jobs"), integer=True, nullable=True),
        })
    resets = _object(metrics.get("resets"))
    history = []
    for window in _list(resets.get("history")):
        window = _object(window)
        worker_id = _public_worker_id(window.get("worker"))
        if worker_id is None:
            continue
        history.append({
            "window_end": _timestamp(window.get("window_end")),
            "worker": worker_id,
            **{field: _number(window.get(field), maximum=100)
               for field in ("utilized_pct", "wasted_pct")},
        })
    allocations = []
    bucket = {"repo": _choice(private_repo_label, ("Private Repos",)), "visibility": "private",
              "share_pct": 0.0, "jobs_count": 0, "by_worker": {}}
    private_entries = []
    for entry in _list(metrics.get("repo_allocation")):
        entry = _object(entry)
        visibility = _choice(entry.get("visibility"), ("public", "private"))
        share = _number(entry.get("share_pct"), maximum=100)
        count = _number(entry.get("jobs_count"), integer=True)
        by_worker = _worker_shares(entry.get("by_worker"))
        repo = entry.get("repo")
        if visibility == "private" or not isinstance(repo, str) or repo not in _PUBLIC_REPOS:
            private_entries.append(entry)
            bucket["share_pct"] += share
            bucket["jobs_count"] += count
        else:
            allocations.append({"repo": repo,
                                "visibility": visibility, "share_pct": share,
                                "jobs_count": count, "by_worker": by_worker})
    if private_entries:
        bucket["by_worker"] = _weighted_private_worker_shares(private_entries)
        allocations.append(bucket)
    flow = _object(metrics.get("flow"))
    backlog = _object(metrics.get("backlog"))
    result = {
        "schema_version": "1.0",
        "generated_at": _timestamp(metrics.get("generated_at")),
        "refresh_interval_seconds": 300,
        "optimization_score": {
            "score": _number(score.get("score"), maximum=100),
            "grade": _choice(score.get("grade"), ("A", "B", "C", "D")),
            "factors": {field: _number(factors.get(field), maximum=100,
                                      nullable=(field == "waste_avoidance"))
                        for field in ("utilization_balance", "waste_avoidance", "gate_throughput")},
        },
        "workers": workers,
        "resets": {
            **{field: _number(resets.get(field), maximum=100, nullable=True)
               for field in ("utilized_pct_avg", "wasted_pct_avg")},
            "completed_windows": _number(resets.get("completed_windows"), integer=True, nullable=True),
            "history": history,
        },
        "repo_allocation": allocations,
        "flow": {
            **{field: _integer(flow.get(field), nullable=True) for field in
               ("prs_merged_7d", "prs_open_waiting_ci", "prs_open_waiting_review")},
            "wip_active_jobs": _number(flow.get("wip_active_jobs"), integer=True, nullable=True),
            "zero_skip_pass_rate_pct": _number(flow.get("zero_skip_pass_rate_pct"), maximum=100, nullable=True),
        },
        "backlog": {
            **{field: _integer(backlog.get(field), nullable=True)
               for field in ("ready_issues_count", "ideas_backlog_count")},
            "estimated_runway_days": _number(backlog.get("estimated_runway_days"), nullable=True),
            "health": _choice(backlog.get("health"), ("healthy", "low", "critical")),
        },
    }
    return result


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _scan_public(metrics, serialized, terms):
    try:
        # JSON escaping can hide quotes/newlines from a text scanner. Scan the
        # exact document AND every decoded key/value with the same DLR rules.
        for text in (serialized, *_strings(metrics)):
            if security.scan_text(text, terms):
                raise PublicSnapshotError("Public snapshot refused by leak scan")
    except PublicSnapshotError:
        raise
    except Exception:
        raise PublicSnapshotError("Public snapshot leak scan unavailable") from None


def publish_snapshot(metrics, output_dir, *, private_terms_path="private_terms.txt",
                     private_terms=(), private_repo_label="Private Repos"):
    """Scan and atomically replace output_dir/metrics.json; return its Path.

    The terms file is mandatory (an explicitly reviewed empty file is valid).
    Missing/unreadable terms, schema errors, scanner errors, and write failures
    raise PublicSnapshotError without overwriting the last good snapshot.
    """
    temporary = None
    try:
        terms = security.load_terms(private_terms_path)
        if terms is None:
            raise PublicSnapshotError("Public snapshot private terms unavailable")
        terms = [*terms, *private_terms]
        if any(not isinstance(term, str) or not term for term in terms):
            raise PublicSnapshotError("Invalid public snapshot private terms")
        public = sanitize_metrics_for_public(metrics, private_repo_label=private_repo_label)
        serialized = json.dumps(public, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
        _scan_public(public, serialized, terms)
        output = Path(output_dir)
        output.mkdir(parents=True, exist_ok=True)
        destination = output / "metrics.json"
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=output,
                                         prefix=".metrics-", suffix=".tmp", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
            # The directory is public static output; terms/input stay elsewhere.
            os.fchmod(handle.fileno(), 0o644)
        os.replace(temporary, destination)
        temporary = None
        return destination
    except PublicSnapshotError:
        raise
    except Exception:
        raise PublicSnapshotError("Public snapshot could not be published") from None
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def generate_launchagent_plist(*, python_path, input_path, output_dir,
                              private_terms_path, working_directory,
                              label="org.dlr.telemetry-publish"):
    """Return plist XML bytes only; never install, load, or run a LaunchAgent."""
    paths = (python_path, input_path, output_dir, private_terms_path, working_directory)
    if any(not Path(path).is_absolute() or "\x00" in str(path) for path in paths):
        raise PublicSnapshotError("LaunchAgent paths must be absolute")
    if not isinstance(label, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", label):
        raise PublicSnapshotError("Invalid LaunchAgent label")
    return plistlib.dumps({
        "Label": label,
        "ProgramArguments": [str(python_path), "-m", "llm_router.telemetry_publish", "publish",
                             "--input", str(input_path), "--output-dir", str(output_dir),
                             "--private-terms", str(private_terms_path)],
        "WorkingDirectory": str(working_directory),
        "StartInterval": 300,
        "RunAtLoad": True,
    }, sort_keys=True)


def main(argv=None):
    """CLI for local publishing or emitting an uninstalled scheduler template."""
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    publish = subcommands.add_parser("publish", help="sanitize and write a local snapshot")
    publish.add_argument("--input", required=True, help="local canonical v1.0 JSON")
    publish.add_argument("--output-dir", required=True)
    publish.add_argument("--private-terms", required=True)
    publish.add_argument("--private-repo-label", default="Private Repos")
    agent = subcommands.add_parser("launchagent", help="emit plist XML only")
    agent.add_argument("--python", required=True, dest="python_path")
    agent.add_argument("--input", required=True, dest="input_path")
    agent.add_argument("--output-dir", required=True)
    agent.add_argument("--private-terms", required=True, dest="private_terms_path")
    agent.add_argument("--working-directory", required=True)
    agent.add_argument("--label", default="org.dlr.telemetry-publish")
    args = parser.parse_args(argv)
    try:
        if args.command == "launchagent":
            options = vars(args).copy()
            options.pop("command")
            sys.stdout.buffer.write(generate_launchagent_plist(**options))
        else:
            with open(args.input, encoding="utf-8") as handle:
                metrics = json.load(handle)
            publish_snapshot(metrics, args.output_dir, private_terms_path=args.private_terms,
                             private_repo_label=args.private_repo_label)
        return 0
    except Exception:
        print("Public snapshot operation refused", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
