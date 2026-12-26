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


def _text(value, *, identifier=False, repo=False):
    if not isinstance(value, str) or not value or len(value) > 200:
        raise PublicSnapshotError("Invalid public label")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise PublicSnapshotError("Unsafe public label")
    pattern = (r"[A-Za-z0-9][A-Za-z0-9_.-]*(?:/[A-Za-z0-9][A-Za-z0-9_.-]*)?"
               if repo else r"[A-Za-z0-9][A-Za-z0-9_-]*")
    if (identifier or repo) and not re.fullmatch(pattern, value):
        raise PublicSnapshotError("Unsafe public identifier")
    if not repo and any(char in value for char in "@/\\~"):
        raise PublicSnapshotError("Unsafe public label")
    return value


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
    return {_text(worker, identifier=True): _number(share, maximum=100)
            for worker, share in _object(value).items()}


def _private_repo_terms(metrics):
    """Keep complete private identifiers; owners and name parts can be public."""
    terms = []
    for entry in _list(metrics.get("repo_allocation")):
        entry = _object(entry)
        if entry.get("visibility") == "private":
            name = entry.get("repo")
            if not isinstance(name, str) or not name:
                raise PublicSnapshotError("Invalid private repository identifier")
            terms.append(name)
    return tuple(terms)


def sanitize_metrics_for_public(metrics, *, private_repo_label="Private Repos"):
    """Copy only v1.0 fields, combining private repos into one numeric bucket.

    Unknown visibility is refused rather than assumed public. Unknown fields,
    including idea titles, job metadata, and nested extension data, are omitted.
    Public names must be intentionally public; publish_snapshot applies the
    private-terms and secret-pattern gate to all surviving strings and keys.
    """
    metrics = _object(metrics)
    if metrics.get("schema_version") != "1.0" or type(metrics.get("refresh_interval_seconds")) is not int or metrics["refresh_interval_seconds"] != 300:
        raise PublicSnapshotError("Unsupported metrics contract")
    score = _object(metrics.get("optimization_score"))
    factors = _object(score.get("factors"))
    workers = []
    for worker in _list(metrics.get("workers")):
        worker = _object(worker)
        workers.append({
            "id": _text(worker.get("id"), identifier=True),
            "label": _text(worker.get("label")),
            **{field: _number(worker.get(field), maximum=100, nullable=True)
               for field in ("used_pct", "remaining_pct")},
            "burn_rate_pct_per_hour": _number(worker.get("burn_rate_pct_per_hour"), nullable=True),
            "reset_at": _timestamp(worker.get("reset_at"), nullable=True),
            "seconds_to_reset": _number(worker.get("seconds_to_reset"), integer=True, nullable=True),
            "status": _choice(worker.get("status"), ("active", "idle", "stale", "exhausted")),
            "active_jobs": _number(worker.get("active_jobs"), integer=True),
        })
    resets = _object(metrics.get("resets"))
    history = []
    for window in _list(resets.get("history")):
        window = _object(window)
        history.append({
            "window_end": _timestamp(window.get("window_end")),
            "worker": _text(window.get("worker"), identifier=True),
            **{field: _number(window.get(field), maximum=100)
               for field in ("utilized_pct", "wasted_pct")},
        })
    allocations = []
    bucket = {"repo": _text(private_repo_label), "visibility": "private",
              "share_pct": 0.0, "jobs_count": 0, "by_worker": {}}
    private_count = 0
    for entry in _list(metrics.get("repo_allocation")):
        entry = _object(entry)
        visibility = _choice(entry.get("visibility"), ("public", "private"))
        share = _number(entry.get("share_pct"), maximum=100)
        count = _number(entry.get("jobs_count"), integer=True)
        by_worker = _worker_shares(entry.get("by_worker"))
        if visibility == "private":
            private_count += 1
            bucket["share_pct"] += share
            bucket["jobs_count"] += count
            for worker, value in by_worker.items():
                bucket["by_worker"][worker] = bucket["by_worker"].get(worker, 0.0) + value
        else:
            allocations.append({"repo": _text(entry.get("repo"), repo=True),
                                "visibility": visibility, "share_pct": share,
                                "jobs_count": count, "by_worker": by_worker})
    if private_count:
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
            "factors": {field: _number(factors.get(field), maximum=100)
                        for field in ("utilization_balance", "waste_avoidance", "gate_throughput")},
        },
        "workers": workers,
        "resets": {
            **{field: _number(resets.get(field), maximum=100)
               for field in ("utilized_pct_avg", "wasted_pct_avg")},
            "completed_windows": _number(resets.get("completed_windows"), integer=True),
            "history": history,
        },
        "repo_allocation": allocations,
        "flow": {
            **{field: _number(flow.get(field), integer=True) for field in
               ("prs_merged_7d", "prs_open_waiting_ci", "prs_open_waiting_review", "wip_active_jobs")},
            "zero_skip_pass_rate_pct": _number(flow.get("zero_skip_pass_rate_pct"), maximum=100, nullable=True),
        },
        "backlog": {
            **{field: _number(backlog.get(field), integer=True)
               for field in ("ready_issues_count", "ideas_backlog_count")},
            "estimated_runway_days": _number(backlog.get("estimated_runway_days"), nullable=True),
            "health": _choice(backlog.get("health"), ("healthy", "low", "critical")),
        },
    }
    # Also protect callers using the sanitizer directly from private repo names
    # accidentally copied into public labels or dictionary keys.
    _scan_public(result, json.dumps(result, ensure_ascii=False, allow_nan=False),
                 (), repo_terms=_private_repo_terms(metrics),
                 private_repo_label=private_repo_label)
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


def _repo_term_pattern(term):
    # Letters extend a token; digits, underscores, and hyphens end it when they
    # join a private name to other text (for example cedar_bot or name2).
    return re.compile(r"(?<![A-Za-z0-9])" + re.escape(term) + r"(?![A-Za-z])", re.IGNORECASE)


def _mask_repo_scan_exempts(text, private_repo_label):
    """Hide the fixed aggregate label and visibility value from repo-term scans."""
    masked = re.sub(r'"visibility": "private"', '"visibility": "\x00"', text)
    masked = re.sub(r'"repo": "' + re.escape(private_repo_label) + r'"',
                    '"repo": "\x00"', masked)
    return masked


def _repo_term_path_exempt(path, value, private_repo_label):
    if len(path) == 3 and path[0] == "repo_allocation" and isinstance(path[1], int):
        if path[2] == "visibility" and value == "private":
            return True
        if path[2] == "repo" and value == private_repo_label:
            return True
    return False


def _repo_terms_leak(metrics, patterns, *, private_repo_label, path=()):
    if isinstance(value := metrics, str):
        if _repo_term_path_exempt(path, value, private_repo_label):
            return False
        return any(pattern.search(value) for pattern in patterns)
    if isinstance(value, dict):
        for key, item in value.items():
            if _repo_terms_leak(key, patterns, private_repo_label=private_repo_label, path=path + (key,)):
                return True
            if _repo_terms_leak(item, patterns, private_repo_label=private_repo_label, path=path + (key,)):
                return True
        return False
    if isinstance(value, list):
        for index, item in enumerate(value):
            if _repo_terms_leak(item, patterns, private_repo_label=private_repo_label, path=path + (index,)):
                return True
        return False
    return False


def _scan_public(metrics, serialized, terms, *, repo_terms=(), private_repo_label="Private Repos"):
    try:
        # Automatic repository terms are complete identifiers, matched as whole
        # tokens. Explicit private terms retain the scanner's substring matching.
        repo_patterns = [_repo_term_pattern(term) for term in repo_terms]
        masked = _mask_repo_scan_exempts(serialized, private_repo_label)
        # JSON escaping can hide quotes/newlines from a text scanner. Scan the
        # exact document AND every decoded key/value with the same DLR rules.
        for text in (serialized, *_strings(metrics)):
            if security.scan_text(text, terms):
                raise PublicSnapshotError("Public snapshot refused by leak scan")
        if any(pattern.search(masked) for pattern in repo_patterns):
            raise PublicSnapshotError("Public snapshot refused by leak scan")
        if _repo_terms_leak(metrics, repo_patterns, private_repo_label=private_repo_label):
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
        _scan_public(public, serialized, terms, repo_terms=_private_repo_terms(metrics),
                     private_repo_label=private_repo_label)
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
