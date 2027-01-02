"""Offline public snapshot tests; all sensitive-looking data is synthetic."""

import copy
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import helpers  # noqa: F401

from llm_router.telemetry_publish import (
    PublicSnapshotError,
    generate_launchagent_plist,
    publish_snapshot,
    sanitize_metrics_for_public,
)


def sample_metrics():
    return {
        "schema_version": "1.0",
        "generated_at": "2026-12-12T12:00:00Z",
        "refresh_interval_seconds": 300,
        "optimization_score": {
            "score": 80, "grade": "B",
            "factors": {"utilization_balance": 80, "waste_avoidance": 90,
                        "gate_throughput": 70},
        },
        "workers": [{"id": "codex", "label": "Codex", "used_pct": 20.0,
                     "remaining_pct": 80.0, "burn_rate_pct_per_hour": None,
                     "reset_at": None, "seconds_to_reset": None,
                     "status": "idle", "active_jobs": 0}],
        "resets": {"utilized_pct_avg": 80.0, "wasted_pct_avg": 20.0,
                   "completed_windows": 1,
                   "history": [{"window_end": "2026-12-12T10:00:00Z",
                                "worker": "codex", "utilized_pct": 80.0,
                                "wasted_pct": 20.0}]},
        "repo_allocation": [
            {"repo": "ovhirup/dynamic-llm-router", "visibility": "public", "share_pct": 40.0,
             "jobs_count": 4, "by_worker": {"codex": 40.0}},
            {"repo": "hidden/cedar", "visibility": "private", "share_pct": 35.0,
             "jobs_count": 3, "by_worker": {"codex": 25.0, "claude": 10.0}},
            {"repo": "hidden/birch", "visibility": "private", "share_pct": 25.0,
             "jobs_count": 2, "by_worker": {"claude": 25.0}},
        ],
        "flow": {"prs_merged_7d": 2, "prs_open_waiting_ci": 1,
                 "prs_open_waiting_review": 0, "zero_skip_pass_rate_pct": None,
                 "wip_active_jobs": 0},
        "backlog": {"ready_issues_count": 4, "ideas_backlog_count": 9,
                    "estimated_runway_days": 2.5, "health": "healthy"},
    }


class SanitizerTests(unittest.TestCase):
    def test_public_score_allows_null_waste_avoidance(self):
        metrics = sample_metrics()
        metrics['optimization_score']['factors']['waste_avoidance'] = None
        metrics['optimization_score']['score'] = 75
        result = sanitize_metrics_for_public(metrics)
        self.assertIsNone(result['optimization_score']['factors']['waste_avoidance'])

    def test_private_aggregation_and_canonical_allowlist(self):
        metrics = sample_metrics()
        private_term = "synthetic-" + "confidential"
        metrics["ideas"] = [{"title": private_term}]
        metrics["backlog"]["titles"] = [private_term]
        metrics["workers"][0]["path"] = "/Users/synthetic/work"
        metrics["repo_allocation"][1].update(
            issue_title=private_term, branch="feature/hidden", email="fake@example.test")
        before = copy.deepcopy(metrics)
        result = sanitize_metrics_for_public(metrics)
        self.assertEqual(result["repo_allocation"], [metrics["repo_allocation"][0], {
            "repo": "Private Repos", "visibility": "private", "share_pct": 60.0,
            "jobs_count": 5, "by_worker": {"claude": 16.0, "codex": 15.0},
        }])
        self.assertEqual(result["backlog"], sample_metrics()["backlog"])
        self.assertEqual(set(result), set(sample_metrics()))
        serialized = json.dumps(result)
        for value in (private_term, "hidden/", "feature/hidden", "fake@", "/Users/"):
            self.assertNotIn(value, serialized)
        self.assertEqual(metrics, before)

    def test_fixed_bucket_and_no_private_repos(self):
        metrics = sample_metrics()
        with self.assertRaises(PublicSnapshotError):
            sanitize_metrics_for_public(metrics, private_repo_label="Private Work")
        metrics["repo_allocation"] = metrics["repo_allocation"][:1]
        self.assertEqual(sanitize_metrics_for_public(metrics), metrics)

    def test_rejects_invalid_schema_and_unknown_visibility(self):
        for field, value in (("schema_version", "2.0"), ("generated_at", "fake@example.test"),
                             ("refresh_interval_seconds", 60)):
            with self.subTest(field=field):
                metrics = sample_metrics()
                metrics[field] = value
                with self.assertRaises(PublicSnapshotError):
                    sanitize_metrics_for_public(metrics)
        metrics = sample_metrics()
        metrics["repo_allocation"][1]["visibility"] = "unknown"
        with self.assertRaises(PublicSnapshotError):
            sanitize_metrics_for_public(metrics)

    def test_rejects_nonfinite_boolean_negative_and_non_numeric_counts(self):
        for value in (float("nan"), float("inf"), True, -1, "title"):
            metrics = sample_metrics()
            metrics["backlog"]["ideas_backlog_count"] = value
            with self.subTest(value=value), self.assertRaises(PublicSnapshotError):
                sanitize_metrics_for_public(metrics)

    def test_unknown_private_workers_stay_in_share_denominator(self):
        metrics = sample_metrics()
        metrics["repo_allocation"] = [
            {"repo": "hidden-a", "visibility": "private", "share_pct": 50.0, "jobs_count": 100,
             "by_worker": {"aider-local": 100.0}},
            {"repo": "hidden-b", "visibility": "private", "share_pct": 50.0, "jobs_count": 100,
             "by_worker": {"codex": 100.0}},
        ]
        combined = sanitize_metrics_for_public(metrics)["repo_allocation"][0]
        self.assertEqual(combined["jobs_count"], 200)
        self.assertEqual(combined["by_worker"], {"codex": 50.0})

    def test_two_known_workers_do_not_absorb_unknown_jobs_across_repos(self):
        from llm_router.telemetry_metrics import build_metrics
        jobs = [dict(repo='hidden-a', worker=worker, visibility='private')
                for worker in ('claude', 'codex', 'unknown')]
        jobs += [dict(repo='hidden-b', worker=worker, visibility='private')
                 for worker in ('claude', 'codex', 'unknown', 'unknown', 'unknown')]
        raw = build_metrics(job_records=jobs, now='2026-12-27T06:00:00Z')
        combined = sanitize_metrics_for_public(raw)['repo_allocation'][0]
        self.assertEqual(combined['jobs_count'], 8)
        self.assertEqual(combined['by_worker'], {'claude': 25.0, 'codex': 25.0})

    def test_private_worker_shares_are_job_weighted_not_summed(self):
        metrics = sample_metrics()
        metrics["repo_allocation"] = [
            {"repo": "hidden-a", "visibility": "private", "share_pct": 33.33, "jobs_count": 100,
             "by_worker": {"claude": 100.0}},
            {"repo": "hidden-b", "visibility": "private", "share_pct": 33.33, "jobs_count": 100,
             "by_worker": {"codex": 100.0}},
            {"repo": "hidden-c", "visibility": "private", "share_pct": 33.34, "jobs_count": 100,
             "by_worker": {"cursor": 100.0}},
        ]
        combined = sanitize_metrics_for_public(metrics)["repo_allocation"][0]
        self.assertEqual(combined["jobs_count"], 300)
        self.assertAlmostEqual(sum(combined["by_worker"].values()), 100.0, places=5)
        self.assertEqual(combined["by_worker"], {
            "claude": 33.333333, "codex": 33.333333, "cursor": 33.333334,
        })

    def test_unknown_backlog_and_flow_counts_publish_as_null(self):
        metrics = sample_metrics()
        metrics["flow"].update(prs_merged_7d=None, prs_open_waiting_ci=None, prs_open_waiting_review=None)
        metrics["backlog"].update(ready_issues_count=None, ideas_backlog_count=None)
        result = sanitize_metrics_for_public(metrics)
        self.assertIsNone(result["flow"]["prs_merged_7d"])
        self.assertIsNone(result["backlog"]["ready_issues_count"])


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.terms = self.root / "private_terms.txt"
        self.terms.write_text("# Synthetic terms only\n", encoding="utf-8")
        self.output = self.root / "site"

    def publish(self, metrics=None, **kwargs):
        return publish_snapshot(sample_metrics() if metrics is None else metrics,
                                self.output, private_terms_path=self.terms, **kwargs)

    def test_atomic_write_same_directory_and_preserve_dashboard(self):
        self.output.mkdir()
        dashboard = self.output / "index.html"
        dashboard.write_text("dashboard", encoding="utf-8")
        destination = self.output / "metrics.json"
        destination.write_text("last good", encoding="utf-8")
        replace = os.replace
        observed = []

        def checked_replace(source, target):
            self.assertEqual(Path(source).parent, self.output)
            self.assertEqual(Path(target), destination)
            self.assertEqual(destination.read_text(), "last good")
            observed.append(json.loads(Path(source).read_text()))
            replace(source, target)

        with patch("llm_router.telemetry_publish.os.replace", side_effect=checked_replace):
            self.assertEqual(self.publish(), destination)
        self.assertEqual(json.loads(destination.read_text()), observed[0])
        self.assertEqual(dashboard.read_text(), "dashboard")
        self.assertEqual(sorted(p.name for p in self.output.iterdir()), ["index.html", "metrics.json"])

    def test_secret_and_private_term_refusal_preserves_previous_file(self):
        private_term = "synthetic-" + "restricted"
        self.terms.write_text(private_term, encoding="utf-8")
        fake_vendor_value = "sk-" + "a" * 24
        label = "VENDOR_" + "CREDENTIAL"
        val = "synthetic" + "value"
        fake_env_line = f"{label}{chr(61)}{val}"
        config_label = "client_" + "secret"
        fake_config_line = f'{config_label}{chr(61)}"{val}"'
        destination = self.publish()
        good = destination.read_bytes()
        for value in (fake_vendor_value, fake_env_line, fake_config_line, private_term.upper()):
            with self.subTest(case=value[:2]):
                metrics = sample_metrics()
                metrics["workers"][0]["label"] = value
                # Exercise the scan gate even if a future sanitizer regresses.
                public = sanitize_metrics_for_public(metrics)
                public["workers"][0]["label"] = value
                with self.assertRaises(PublicSnapshotError) as caught:
                    with patch("llm_router.telemetry_publish.sanitize_metrics_for_public",
                               return_value=public):
                        self.publish(metrics)
                self.assertNotIn(value, str(caught.exception))
                self.assertEqual(destination.read_bytes(), good)
                self.assertEqual(list(self.output.iterdir()), [destination])

    def test_scans_strings_after_json_escaping(self):
        destination = self.publish()
        good = destination.read_bytes()
        config_label = "client_" + "secret"
        fake_value = "madeup" + "value"
        self.terms.write_text('never"public', encoding="utf-8")
        for label in (f'{config_label}{chr(61)}"{fake_value}"', 'never"public'):
            for public in ({"label": label}, {label: 1}):
                with self.subTest(public=public):
                    with patch("llm_router.telemetry_publish.sanitize_metrics_for_public",
                               return_value=public):
                        with self.assertRaises(PublicSnapshotError):
                            self.publish()
                    self.assertEqual(destination.read_bytes(), good)

    def test_explicit_private_terms_still_match_substrings(self):
        destination = self.publish()
        good = destination.read_bytes()
        private_term = "oDe"
        for source in ("file", "argument"):
            with self.subTest(source=source):
                self.terms.write_text(private_term if source == "file" else "", encoding="utf-8")
                terms = (private_term,) if source == "argument" else ()
                with self.assertRaises(PublicSnapshotError):
                    self.publish(private_terms=terms)
                self.assertEqual(destination.read_bytes(), good)

    def test_private_worker_labels_are_replaced_by_fixed_public_labels(self):
        for label in ("Cedar", "Working on CEDAR today", "cedar_bot", "cedar2",
                      "cedar-bot", "2cedar", "hidden/name_v2", "/Users/synthetic",
                      "fake@example.test", "bad\nlabel", None, {"private": "cedar"}):
            with self.subTest(label=label):
                metrics = sample_metrics()
                metrics["repo_allocation"][1]["repo"] = "cedar"
                metrics["workers"][0]["label"] = label
                result = json.loads(self.publish(metrics).read_text())
                self.assertEqual(result["workers"][0], sample_metrics()["workers"][0])
                self.assertNotIn("cedar", json.dumps(result).lower())

    def test_supported_workers_have_fixed_labels_everywhere(self):
        for worker_id, label in (("claude", "Claude"), ("codex", "Codex"),
                                 ("cursor", "Cursor"), ("grok-build", "Grok Build"),
                                 ("grok-bot", "Grok Bot"), ("developer", "Developer"),
                                 ("local", "Local")):
            with self.subTest(worker_id=worker_id):
                metrics = sample_metrics()
                metrics["workers"][0].update(id=worker_id, label="2cedar")
                metrics["resets"]["history"][0]["worker"] = worker_id
                metrics["repo_allocation"][0]["by_worker"] = {worker_id: 40.0}
                result = json.loads(self.publish(metrics).read_text())
                self.assertEqual(result["workers"][0]["id"], worker_id)
                self.assertEqual(result["workers"][0]["label"], label)
                self.assertEqual(result["resets"]["history"][0]["worker"], worker_id)
                self.assertEqual(result["repo_allocation"][0]["by_worker"], {worker_id: 40.0})
                self.assertNotIn("cedar", json.dumps(result).lower())

    def test_unknown_worker_identities_are_omitted_everywhere(self):
        for worker_id in ("2cedar", "cedar_bot", "hidden/name_v2", "Codex"):
            with self.subTest(worker_id=worker_id):
                metrics = sample_metrics()
                metrics["workers"].append(dict(metrics["workers"][0], id=worker_id))
                metrics["resets"]["history"].append(
                    dict(metrics["resets"]["history"][0], worker=worker_id))
                for entry in metrics["repo_allocation"]:
                    entry["by_worker"][worker_id] = 10.0
                result = json.loads(self.publish(metrics).read_text())
                expected = sanitize_metrics_for_public(sample_metrics())
                self.assertEqual(result, expected)

    def test_only_approved_public_repositories_are_named(self):
        for name in ("dynamic-llm-router", "ovhirup/dynamic-llm-router"):
            metrics = sample_metrics()
            metrics["repo_allocation"][0]["repo"] = name
            result = json.loads(self.publish(metrics).read_text())
            self.assertEqual(result["repo_allocation"][0], metrics["repo_allocation"][0])
        for name in ("hidden/public", "hidden/cedar", "HIDDEN/CEDAR", "2cedar", None):
            with self.subTest(name=name):
                metrics = sample_metrics()
                metrics["repo_allocation"][0]["repo"] = name
                result = json.loads(self.publish(metrics).read_text())
                self.assertEqual(result["repo_allocation"], [{
                    "repo": "Private Repos", "visibility": "private", "share_pct": 100.0,
                    "jobs_count": 9, "by_worker": {"claude": 8.888889, "codex": 26.111111},
                }])
        metrics = sample_metrics()
        metrics["repo_allocation"][0]["visibility"] = "private"
        self.assertEqual(len(json.loads(self.publish(metrics).read_text())["repo_allocation"]), 1)

    def test_private_names_matching_schema_and_enum_words_publish(self):
        for name in ("jobs", "review", "private", "repos", "idle", "codex", "1.0"):
            with self.subTest(name=name):
                metrics = sample_metrics()
                metrics["repo_allocation"][1]["repo"] = name
                metrics["repo_allocation"][2]["repo"] = name
                result = json.loads(self.publish(metrics).read_text())
                self.assertEqual(result["repo_allocation"][-1], {
                    "repo": "Private Repos", "visibility": "private", "share_pct": 60.0,
                    "jobs_count": 5, "by_worker": {"claude": 16.0, "codex": 15.0},
                })
                serialized = json.dumps(result)
                self.assertNotIn(f'"repo": "{name}"', serialized)
                self.assertEqual(sanitize_metrics_for_public(metrics), result)

    def test_missing_terms_and_scanner_errors_fail_closed_before_writing(self):
        self.terms.unlink()
        with self.assertRaises(PublicSnapshotError):
            self.publish()
        self.assertFalse(self.output.exists())
        self.terms.write_text("", encoding="utf-8")
        with patch("llm_router.telemetry_publish.security.scan_text", side_effect=OSError("synthetic")):
            with self.assertRaises(PublicSnapshotError):
                self.publish()
        self.assertFalse(self.output.exists())

    def test_replace_failure_preserves_good_file_and_cleans_temp(self):
        destination = self.publish()
        good = destination.read_bytes()
        with patch("llm_router.telemetry_publish.os.replace", side_effect=OSError("synthetic")):
            with self.assertRaises(PublicSnapshotError):
                self.publish()
        self.assertEqual(destination.read_bytes(), good)
        self.assertEqual(list(self.output.iterdir()), [destination])

    def test_cli_success_and_nonzero_refusal_without_sensitive_output(self):
        source = self.root / "input.json"
        source.write_text(json.dumps(sample_metrics()), encoding="utf-8")
        command = [sys.executable, "-m", "llm_router.telemetry_publish", "publish",
                   "--input", str(source), "--output-dir", str(self.output),
                   "--private-terms", str(self.terms)]
        env = os.environ.copy()
        src = str(Path(__file__).resolve().parents[1] / "src")
        env["PYTHONPATH"] = os.pathsep.join(filter(None, (src, env.get("PYTHONPATH"))))
        good = subprocess.run(command, capture_output=True, text=True, env=env)
        self.assertEqual(good.returncode, 0, good.stderr)
        before = (self.output / "metrics.json").read_bytes()
        private_term = "synthetic-" + "restricted"
        self.terms.write_text(private_term, encoding="utf-8")
        metrics = sample_metrics()
        metrics["repo_allocation"][0]["visibility"] = "unknown"
        source.write_text(json.dumps(metrics), encoding="utf-8")
        bad = subprocess.run(command, capture_output=True, text=True, env=env)
        self.assertNotEqual(bad.returncode, 0)
        self.assertNotIn(private_term, bad.stdout + bad.stderr)
        self.assertEqual((self.output / "metrics.json").read_bytes(), before)


class LaunchAgentTests(unittest.TestCase):
    def test_plist_is_parseable_and_schedules_every_five_minutes(self):
        content = generate_launchagent_plist(
            python_path="/opt/dlr env/bin/python", input_path="/opt/dlr/input.json",
            output_dir="/opt/site & dashboard", private_terms_path="/opt/dlr/private_terms.txt",
            working_directory="/opt/dlr", label="org.example.dlr.snapshot")
        plist = plistlib.loads(content)
        self.assertEqual(plist["StartInterval"], 300)
        self.assertTrue(plist["RunAtLoad"])
        self.assertEqual(plist["Label"], "org.example.dlr.snapshot")
        self.assertEqual(plist["WorkingDirectory"], "/opt/dlr")
        self.assertEqual(plist["ProgramArguments"], [
            "/opt/dlr env/bin/python", "-m", "llm_router.telemetry_publish", "publish",
            "--input", "/opt/dlr/input.json", "--output-dir", "/opt/site & dashboard",
            "--private-terms", "/opt/dlr/private_terms.txt"])
        self.assertNotIn("EnvironmentVariables", plist)

    def test_plist_requires_absolute_paths(self):
        with self.assertRaises(PublicSnapshotError):
            generate_launchagent_plist(python_path="python", input_path="input.json",
                                      output_dir="site", private_terms_path="private_terms.txt",
                                      working_directory=".")


if __name__ == "__main__":
    unittest.main()
