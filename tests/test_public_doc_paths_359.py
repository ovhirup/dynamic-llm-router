"""Keep public setup and design docs independent of a maintainer's checkout."""
from pathlib import Path
import re
import tempfile
import unittest


HOME_PATH = re.compile(r'~/dev/|/Users/')
EXEMPT = {'CHANGELOG', 'COPYRIGHT', 'LICENSE'}
ROOT = Path(__file__).resolve().parents[1]


def home_path_hits(root):
    paths = [root / 'README.md', *sorted((root / 'docs').rglob('*.md'))]
    for path in paths:
        rel = path.relative_to(root)
        if rel.parts[:2] == ('docs', 'maintainer') or path.stem.upper() in EXEMPT:
            continue
        for line_no, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
            if HOME_PATH.search(line):
                yield f'{rel}:{line_no}'


class PublicDocPathsTest(unittest.TestCase):
    def test_public_docs_do_not_assume_personal_home_paths(self):
        self.assertEqual(list(home_path_hits(ROOT)), [],
                         'Use a relative path or a documented placeholder instead.')

    def test_scan_reports_paths_but_ignores_maintainer_notes_and_licenses(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            docs = root / 'docs'
            (docs / 'maintainer').mkdir(parents=True)
            (root / 'README.md').write_text('~/dev/example\n', encoding='utf-8')
            (docs / 'guide.md').write_text('Intro\n/Users/example\n', encoding='utf-8')
            (docs / 'maintainer' / 'notes.md').write_text('/Users/example\n', encoding='utf-8')
            (docs / 'LICENSE.md').write_text('/Users/example\n', encoding='utf-8')
            self.assertEqual(list(home_path_hits(root)), ['README.md:1', 'docs/guide.md:2'])
