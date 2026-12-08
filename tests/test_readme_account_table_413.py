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
        self.assertIn('chatgpt plus', routing_row)
        self.assertIn('supergrok', routing_row)
        self.assertIn('cursor pro', routing_row)
        self.assertIn('consult: always', routing_row)
        self.assertIn('consult: fallback', routing_row)
        for plan in ('supergrok', 'cursor pro'):
            self.assertIn('opt in', routing_row.split(plan, 1)[1].split('. ', 1)[0])
        self.assertRegex(routing_row, r'codex.*on by default|on by default.*codex')
        self.assertIn('unmetered_workers', routing_row)
        self.assertIn('claude', routing_row)

        run_job_row = _row_for(rows, 'run-job').casefold()
        self.assertRegex(run_job_row, r'vendor|sign-in|signed in')
        self.assertIn('demo', run_job_row)
        self.assertIn('personal claude pro', run_job_row)
        self.assertIn('employer', run_job_row)

        review_row = _row_for(rows, 'review').casefold()
        self.assertIn('personal', review_row)
        self.assertIn('claude pro', review_row)
        self.assertRegex(review_row, r'employer|enterprise|work account')

        quickstart_section = readme.split(
            '## Quickstart (no AI account needed)\n', 1)[1].split('\n## ', 1)[0]
        blocks = re.findall(r'```sh\n(.*?)```', quickstart_section, re.DOTALL)
        self.assertTrue(any('sh examples/demo/setup.sh --quickstart' in block
                            for block in blocks))
        self.assertRegex(quickstart_section.casefold(),
                         r'same.*run-job|run-job.*same')


if __name__ == '__main__':
    unittest.main()
