"""Public README account requirements for the prototype."""
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]


def _account_section(readme: str) -> str:
    match = re.search(r'^## What needs which account\s*\n(.*?)(?=^## |\Z)',
                      readme, re.M | re.S)
    if match is None:
        raise AssertionError('missing account requirements section')
    return match.group(1)


def _feature_rows(section: str) -> list[list[str]]:
    rows = []
    for line in section.splitlines():
        if not line.startswith('|') or re.match(r'^\|\s*[-:]+\s*\|', line):
            continue
        cells = [cell.strip() for cell in line.strip('|').split('|')]
        if len(cells) < 3:
            continue
        if cells[0].casefold() == 'feature':
            continue
        rows.append(cells)
    return rows


def _row_for(rows: list[list[str]], needle: str) -> str:
    needle_cf = needle.casefold()
    for cells in rows:
        if needle_cf in cells[0].casefold():
            return ' '.join(cells)
    raise AssertionError(f'no account-table row mentions {needle!r}')


class ReadmeAccountTableTests(unittest.TestCase):
    def test_account_table_covers_features_and_zero_account_path(self):
        readme = (ROOT / 'README.md').read_text()
        section = _account_section(readme)
        rows = _feature_rows(section)
        self.assertGreaterEqual(len(rows), 8)
        self.assertTrue(any('account' in row[0].casefold() and 'optional' in row[2].casefold()
                            for row in rows))

        for feature in ('quickstart', 'routing', 'run-job', 'review',
                        'quota refresh', 'local model', 'stackwich', 'notch'):
            with self.subTest(feature=feature):
                _row_for(rows, feature)

        quickstart_row = _row_for(rows, 'quickstart').casefold()
        self.assertRegex(quickstart_row, r'\b(no account|none|no sign-in)\b')
        self.assertIn('examples/demo/setup.sh', quickstart_row)
        self.assertIn('--quickstart', quickstart_row)
        self.assertIn('run-job', quickstart_row)

        routing_row = _row_for(rows, 'routing').casefold()
        codex, grok, cursor, claude = (
            routing_row.split('**chatgpt plus**', 1)[1].split('**supergrok**', 1)[0],
            routing_row.split('**supergrok**', 1)[1].split('**cursor pro**', 1)[0],
            routing_row.split('**cursor pro**', 1)[1].split('**claude code**', 1)[0],
            routing_row.split('**claude code**', 1)[1],
        )
        for text, marker, consult in ((codex, 'on by default', 'always'),
                                      (grok, 'opt in', 'always'),
                                      (cursor, 'opt in', 'fallback')):
            self.assertIn(marker, text)
            self.assertIn('consult: ' + consult, text)
        for marker in ('no supported meter', 'unmetered_workers', 'experimental reader off'):
            self.assertIn(marker, claude)
        for feature in ('run-job', 'review'):
            row = _row_for(rows, feature).casefold()
            for marker in ('personal claude pro', 'preflight', 'work or unknown',
                           'claude_account_check.enabled', 'claude_account_check.preflight', 'job-time'):
                self.assertIn(marker, row)
        self.assertIn('conditional', _row_for(rows, 'review').casefold())
        self.assertIn('only with', _row_for(rows, 'run-job').casefold())
        self.assertIn('demo', _row_for(rows, 'run-job').casefold())
        self.assertIn('run-task', _row_for(rows, 'quota refresh').casefold())
        for cells in rows:
            with self.subTest(feature=cells[0]):
                expected = 'required' if ('routing' in cells[0].casefold() or
                                          'run-job' in cells[0].casefold()) else 'optional'
                self.assertIn(expected, cells[2].casefold())

        quickstart_section = readme.split(
            '## Quickstart (no AI account needed)\n', 1)[1].split('\n## ', 1)[0]
        blocks = re.findall(r'```sh\n(.*?)```', quickstart_section, re.DOTALL)
        self.assertTrue(any('sh examples/demo/setup.sh --quickstart' in block
                            for block in blocks))
        self.assertRegex(quickstart_section.casefold(),
                         r'same.*run-job|run-job.*same')


if __name__ == '__main__':
    unittest.main()
