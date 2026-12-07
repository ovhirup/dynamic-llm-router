"""Docs hygiene check (#359): no home-directory paths in public docs.

The scan logic lives here so the workflow and the tests run the same code. The workflow
`.github/workflows/docs-hygiene.yml` runs this file with the scan flag and the repository root.
Sample paths are joined from pieces at runtime so this file holds no such literal itself.
"""
from pathlib import Path
import re
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
BASELINE_REL = '.github/docs-hygiene-baseline.txt'
WORKFLOW_REL = '.github/workflows/docs-hygiene.yml'
# Largest baseline ever accepted. Lower it when entries are removed; never raise it.
BASELINE_CEILING = 0

_TEXT_SUFFIXES = {'.md', '.mmd', '.txt', '.rst'}
_EXEMPT_ROOT_PREFIXES = ('CHANGELOG', 'COPYRIGHT', 'LICENSE')
_EXEMPT_DIRS = ('docs/maintainer/',)
# Any position except inside a longer path or URL (after a letter, digit or dot) or after a
# <repo> placeholder. A deny-list, so '=', '|', '**' and 'file://' cannot hide a home path.
_LEAD = r'(?<![A-Za-z0-9.])(?<!<repo>)'
_NAME = r'[A-Za-z0-9_.-]'


def _patterns():
    tilde_dev = '~' + '/' + 'dev' + '/'
    users = '/' + 'Users' + '/'
    home = '/' + 'home' + '/'
    return (
        ('tilde-dev-path', re.compile(_LEAD + re.escape(tilde_dev))),
        ('macos-home-path', re.compile(_LEAD + re.escape(users) + _NAME)),
        ('linux-home-path', re.compile(_LEAD + re.escape(home) + _NAME)),
    )


def public_doc_files(root):
    """Root-level markdown (minus CHANGELOG, COPYRIGHT, LICENSE) and docs/ outside docs/maintainer/."""
    root = Path(root)
    found = []
    for path in sorted(root.glob('*')):
        if path.is_file() and path.suffix.lower() in _TEXT_SUFFIXES \
                and not path.name.upper().startswith(_EXEMPT_ROOT_PREFIXES):
            found.append(path)
    docs = root / 'docs'
    if docs.is_dir():
        for path in sorted(docs.rglob('*')):
            rel = path.relative_to(root).as_posix()
            if path.is_file() and path.suffix.lower() in _TEXT_SUFFIXES \
                    and not rel.startswith(_EXEMPT_DIRS):
                found.append(path)
    return found


def load_baseline(path):
    """Return {relative path: reason}. Lines are 'path | reason'; '#' starts a comment."""
    entries = {}
    path = Path(path)
    if not path.is_file():
        return entries
    for raw in path.read_text(encoding='utf-8').splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        rel, sep, reason = line.partition('|')
        entries[rel.strip()] = reason.strip() if sep else ''
    return entries


def find_offenders(root):
    """Return a list of (relative path, line number, rule). Matched text is never returned."""
    root = Path(root)
    hits = []
    for path in public_doc_files(root):
        rel = path.relative_to(root).as_posix()
        text = path.read_text(encoding='utf-8', errors='replace')
        for number, line in enumerate(text.splitlines(), 1):
            for rule, pattern in _patterns():
                if pattern.search(line):
                    hits.append((rel, number, rule))
    return hits


def scan(root, baseline=None):
    """Return a list of problem strings; empty means the tree passes."""
    root = Path(root)
    entries = load_baseline(baseline if baseline is not None else root / BASELINE_REL)
    hits = find_offenders(root)
    problems = [f'{rel}:{number}: {rule} (home-directory path in public docs)'
                for rel, number, rule in hits if rel not in entries]
    offending = {rel for rel, _, _ in hits}
    for rel, reason in sorted(entries.items()):
        if not reason:
            problems.append(f'{BASELINE_REL}: entry {rel} has no reason')
        if rel not in offending:
            problems.append(f'{BASELINE_REL}: entry {rel} is fixed; remove it (the baseline only shrinks)')
    if len(entries) > BASELINE_CEILING:
        problems.append(f'{BASELINE_REL}: {len(entries)} entries exceed the ceiling of {BASELINE_CEILING}')
    return problems


def main(argv):
    if len(argv) != 2 or argv[0] != '--scan':
        print('usage: test_docs_hygiene_359.py --scan <repo root>', file=sys.stderr)
        return 2
    problems = scan(argv[1])
    for problem in problems:
        print(problem)
    if problems:
        print('docs hygiene: FAIL. Move maintainer-only paths to docs/maintainer/ or use a generic path.')
        return 1
    print('docs hygiene: OK')
    return 0


def _sample_home_line():
    return 'Clone into ' + '~' + '/dev/' + 'example-repo first.\n'


def _sample_macos_line():
    return 'See `' + '/' + 'Users' + '/' + 'someone/notes.md`.\n'


class DocsHygieneScanTests(unittest.TestCase):
    def _tree(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / 'docs' / 'maintainer').mkdir(parents=True)
        (root / 'README.md').write_text('# Sample\nUse /path/to/repo and ~/.config/tool.\n', encoding='utf-8')
        (root / 'docs' / 'guide.md').write_text('Generic paths only.\n', encoding='utf-8')
        return root

    def test_clean_tree_passes(self):
        self.assertEqual(scan(self._tree()), [])

    def test_planted_tilde_dev_path_in_docs_fails(self):
        root = self._tree()
        (root / 'docs' / 'new.md').write_text(_sample_home_line(), encoding='utf-8')
        problems = scan(root)
        self.assertEqual(len(problems), 1)
        self.assertIn('docs/new.md:1: tilde-dev-path', problems[0])
        self.assertEqual(main(['--scan', str(root)]), 1)

    def test_planted_macos_home_path_in_readme_fails(self):
        root = self._tree()
        with (root / 'README.md').open('a', encoding='utf-8') as handle:
            handle.write(_sample_macos_line())
        self.assertIn('README.md:3: macos-home-path', '\n'.join(scan(root)))

    def test_planted_linux_home_path_fails(self):
        root = self._tree()
        (root / 'docs' / 'linux.md').write_text('Logs in ' + '/' + 'home' + '/' + 'someone/x\n', encoding='utf-8')
        self.assertIn('linux-home-path', '\n'.join(scan(root)))

    def test_exempt_locations_pass(self):
        root = self._tree()
        for rel in ('CHANGELOG.md', 'COPYRIGHT.md', 'LICENSE.txt', 'docs/maintainer/notes.md'):
            (root / rel).write_text(_sample_home_line() + _sample_macos_line(), encoding='utf-8')
        self.assertEqual(scan(root), [])

    def test_baselined_file_passes_but_entry_needs_reason_and_ceiling(self):
        root = self._tree()
        (root / 'docs' / 'old.md').write_text(_sample_home_line(), encoding='utf-8')
        base = root / 'baseline.txt'
        base.write_text('# comment\ndocs/old.md | legacy example kept until rewrite\n', encoding='utf-8')
        problems = scan(root, base)
        self.assertFalse(any('docs/old.md:1' in p for p in problems), problems)
        if BASELINE_CEILING < 1:
            self.assertTrue(any('ceiling' in p for p in problems), problems)
        base.write_text('docs/old.md\n', encoding='utf-8')
        self.assertTrue(any('has no reason' in p for p in scan(root, base)))

    def test_stale_baseline_entry_fails_so_baseline_only_shrinks(self):
        root = self._tree()
        base = root / 'baseline.txt'
        base.write_text('docs/guide.md | was fixed already\n', encoding='utf-8')
        self.assertTrue(any('is fixed; remove it' in p for p in scan(root, base)))

    def test_without_the_check_a_planted_path_goes_unnoticed(self):
        # The planted path is real text in the tree; only the scan catches it.
        root = self._tree()
        (root / 'docs' / 'new.md').write_text(_sample_home_line(), encoding='utf-8')
        self.assertIn('~' + '/dev/', (root / 'docs' / 'new.md').read_text(encoding='utf-8'))
        self.assertNotEqual(scan(root), [])

    def test_home_paths_after_operators_and_schemes_still_fail(self):
        users = '/' + 'Users' + '/' + 'someone'
        linux = '/' + 'home' + '/' + 'someone'
        tilde = '~' + '/' + 'dev' + '/' + 'repo'
        offenders = [
            'opt=' + users,
            'opt|' + users,
            'see **' + users + '/x',
            'file://' + users + '/x',
            'opt=' + linux,
            'opt|' + linux,
            'see **' + linux + '/x',
            'file://' + linux + '/x',
            'opt=' + tilde,
            'opt|' + tilde,
            'see **' + tilde,
            'note ' + tilde + ' end',
        ]
        for line in offenders:
            root = self._tree()
            (root / 'docs' / 'case.md').write_text(line + '\n', encoding='utf-8')
            self.assertNotEqual(scan(root), [], msg=line)

    def test_web_urls_and_repo_placeholders_pass(self):
        safe = [
            'Read https://example.com/' + 'Users' + '/guide for details.',
            'Open <repo>/' + 'home' + '/index.md in the worktree.',
            'Open <repo>/' + 'Users' + '/index.md in the worktree.',
            'Join us at http://example.org/' + 'home' + '/docs.',
        ]
        for line in safe:
            root = self._tree()
            (root / 'docs' / 'ok.md').write_text(line + '\n', encoding='utf-8')
            self.assertEqual(scan(root), [], msg=line)


class DocsHygieneRepoTests(unittest.TestCase):
    def test_repository_docs_pass_the_scan(self):
        self.assertEqual(scan(ROOT), [])

    def test_baseline_entries_each_have_a_reason(self):
        entries = load_baseline(ROOT / BASELINE_REL)
        self.assertTrue((ROOT / BASELINE_REL).is_file())
        self.assertLessEqual(len(entries), BASELINE_CEILING)
        for rel, reason in entries.items():
            self.assertTrue(reason, rel)

    def test_workflow_runs_this_scan(self):
        text = (ROOT / WORKFLOW_REL).read_text(encoding='utf-8')
        self.assertIn('tests/test_docs_hygiene_359.py --scan .', text)
        self.assertIn('pull_request', text)

    def test_moved_maintainer_notes_leave_pointers(self):
        brain = (ROOT / 'docs' / 'ROUTER_BRAIN.md').read_text(encoding='utf-8')
        self.assertIn('maintainer/README.md', brain)
        self.assertTrue((ROOT / 'docs' / 'maintainer' / 'README.md').is_file())

    def test_public_docs_drop_owner_gate_wording(self):
        workers = (ROOT / 'docs' / 'workers.md').read_text(encoding='utf-8')
        self.assertNotIn('fix with the owner', workers)
        self.assertNotIn('with the owner', workers)
        self.assertIn('human approver / repository admin', workers)
        self.assertIn('chmod 600', workers)
        self.assertIn('secret-tool', workers)
        self.assertIn('macOS only (Apple Silicon)', workers)
        strategy = (ROOT / 'docs' / 'STRATEGY_WORKERS_FALLBACK.md').read_text(encoding='utf-8')
        self.assertIn("human approver's", strategy)

    def test_readme_explains_tasks_vault_and_feature_needs(self):
        readme = (ROOT / 'README.md').read_text(encoding='utf-8')
        self.assertIn('What `tasks/` and `vault/` are', readme)
        built = readme.split('### Built', 1)[1].split('### Coming', 1)[0]
        bullets = [line for line in built.splitlines() if line.startswith('- **')]
        self.assertGreaterEqual(len(bullets), 8)
        for line in bullets:
            self.assertIn('*Needs:*', line)


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
