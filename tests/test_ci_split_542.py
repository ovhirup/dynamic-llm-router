"""CI split into a fast PR gate and a full main/nightly matrix (#542).

Standard library only: the workflow YAML is read as text and the matrix JSON literals are parsed with json.
"""
import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / '.github' / 'workflows'
GATED = ('ci.yml', 'gate-ubuntu.yml', 'hermetic-git-config.yml', 'quickstart.yml', 'wheel-install.yml')
CONCURRENCY = (
    "concurrency:\n"
    "  group: ${{ github.workflow }}-${{ github.ref }}-${{ github.event_name == 'pull_request' && 'pr' || github.sha }}\n"
    "  cancel-in-progress: ${{ github.event_name == 'pull_request' }}\n"
)
PR_EXPR = re.compile(r"fromJSON\(github\.event_name == 'pull_request' && '(\[.*?\])' \|\| '(\[.*?\])'\)")
FULL_PYTHONS = {'3.10', '3.11', '3.12', '3.13'}
FULL_OSES = {'ubuntu-latest', 'macos-latest'}


def read(name):
    return (WORKFLOWS / name).read_text()


def triggers(text):
    """The top-level `on:` block (up to the next top-level key)."""
    match = re.search(r'^on:\n(.*?)(?=^\S)', text, re.M | re.S)
    return match.group(1) if match else ''


def job(text, name):
    """One job's block under `jobs:` (two-space indented key up to the next two-space key)."""
    match = re.search(rf'^  {re.escape(name)}:\n(.*?)(?=^  \S|\Z)', text, re.M | re.S)
    return match.group(1) if match else ''


def split_matrix(block):
    """(pr_entries, full_entries) from the single fromJSON PR/full matrix expression in a job block."""
    found = PR_EXPR.findall(block)
    if len(found) != 1:
        raise AssertionError(f'expected one PR/full fromJSON matrix expression, found {len(found)}')
    pr, full = found[0]
    return json.loads(pr), json.loads(full)


class TriggerTests(unittest.TestCase):
    def test_every_workflow_runs_on_pr_main_nightly_and_dispatch(self):
        for name in GATED:
            with self.subTest(workflow=name):
                on = triggers(read(name))
                self.assertIn('  pull_request:', on)
                self.assertRegex(on, r'  push:\n    branches: \[main\]')
                self.assertRegex(on, r"  schedule:\n    - cron: '[^']+'")
                self.assertIn('  workflow_dispatch:', on)

    def test_concurrency_from_539_is_preserved_in_every_workflow(self):
        for name in GATED:
            with self.subTest(workflow=name):
                self.assertIn(CONCURRENCY, read(name))

    def test_no_job_is_skipped_by_event(self):
        # A PR check must never be skipped; the split only narrows matrices.
        for name in GATED:
            with self.subTest(workflow=name):
                self.assertNotRegex(read(name), r'^\s+if:.*event_name', msg='job-level event condition')


class CiMatrixTests(unittest.TestCase):
    def setUp(self):
        self.ci = read('ci.yml')
        self.test_job = job(self.ci, 'test')

    def test_pr_matrix_is_two_ubuntu_pythons_and_one_macos_python(self):
        pr, _ = split_matrix(self.test_job)
        combos = sorted((entry['os'], entry['python']) for entry in pr)
        self.assertEqual(combos, [('macos-latest', '3.12'), ('ubuntu-latest', '3.11'), ('ubuntu-latest', '3.13')])

    def test_full_matrix_is_every_python_on_both_oses(self):
        _, full = split_matrix(self.test_job)
        combos = {(entry['os'], entry['python']) for entry in full}
        self.assertEqual(combos, {(o, p) for o in FULL_OSES for p in FULL_PYTHONS})
        self.assertEqual(len(full), 8)

    def test_check_names_keep_os_then_python_order(self):
        # `test (<os>, <python>)` check names depend on key order in each include entry.
        pr, full = split_matrix(self.test_job)
        for entry in pr + full:
            self.assertEqual(list(entry), ['os', 'python'])
        self.assertIn('runs-on: ${{ matrix.os }}', self.test_job)
        self.assertIn('python-version: ${{ matrix.python }}', self.test_job)

    def test_every_pr_test_job_runs_full_suite_and_records_zero_skip_evidence(self):
        self.assertIn('python -m unittest discover -t . -s . -v', self.test_job)
        self.assertIn('python -m llm_router.ci_suite_evidence "$RUNNER_TEMP/full-suite.log" --head "$SUITE_HEAD"',
                      self.test_job)
        self.assertIn('github.event.pull_request.head.sha || github.sha', self.test_job)

    def test_leak_scan_and_dlr_check_still_run_on_pull_request(self):
        self.assertIn('  pull_request:', triggers(self.ci))
        leak = job(self.ci, 'leak-scan')
        dlr = job(self.ci, 'dlr-check')
        self.assertIn('llm-router scan . --history', leak)
        self.assertIn('No home-directory paths', leak)
        self.assertIn('llm-router check --repo "$GITHUB_WORKSPACE"', dlr)
        for block in (leak, dlr):
            self.assertNotIn('if:', block.split('steps:')[0])
            self.assertNotIn('matrix', block)


class OtherWorkflowMatrixTests(unittest.TestCase):
    def test_gate_covers_remaining_pythons_on_pr_and_all_four_in_full(self):
        pr, full = split_matrix(job(read('gate-ubuntu.yml'), 'gate'))
        self.assertEqual(pr, ['3.10', '3.12'])
        self.assertEqual(set(full), FULL_PYTHONS)
        ci_pr, _ = split_matrix(job(read('ci.yml'), 'test'))
        ubuntu_pr = {e['python'] for e in ci_pr if e['os'] == 'ubuntu-latest'}
        self.assertEqual(ubuntu_pr | set(pr), FULL_PYTHONS, 'every Python runs on Ubuntu for each PR')

    def test_hermetic_quickstart_and_wheel_keep_their_pr_coverage(self):
        hermetic = read('hermetic-git-config.yml')
        self.assertIn('GIT_CONFIG_COUNT: "not-a-count"', hermetic)
        self.assertIn('python -m unittest discover -t . -s . -v', hermetic)
        for name in ('quickstart.yml', 'wheel-install.yml'):
            with self.subTest(workflow=name):
                self.assertRegex(read(name), r'os:\s*\[ubuntu-latest,\s*macos-latest\]')


class DocsTests(unittest.TestCase):
    def test_gate_doc_requires_only_suite_checks_that_run_on_pull_requests(self):
        # A required check that never reports on a PR would block every merge (#542 with #553).
        pr, _ = split_matrix(job(read('ci.yml'), 'test'))
        doc = (ROOT / 'docs' / 'ci-single-suite-gate.md').read_text()
        named = set(re.findall(r'test \(([\w-]+, 3\.\d+)\)', doc))
        self.assertTrue(named)
        self.assertLessEqual(named, {f"{entry['os']}, {entry['python']}" for entry in pr})

    def test_check_doc_describes_split_and_leaves_required_checks_to_maintainer(self):
        doc = (ROOT / 'docs' / 'check.md').read_text()
        self.assertIn('## PR and nightly CI split', doc)
        for name in ('test (ubuntu-latest, 3.11)', 'test (ubuntu-latest, 3.13)', 'test (macos-latest, 3.12)',
                     'leak-scan', 'dlr-check', 'workflow_dispatch'):
            self.assertIn(name, doc)
        self.assertIn('human maintainer', doc)
        self.assertIn('required checks', doc)


if __name__ == '__main__':
    unittest.main()
