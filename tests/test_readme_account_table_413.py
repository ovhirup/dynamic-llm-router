"""Public README account requirements for the prototype."""
from pathlib import Path
import re
import unittest


class ReadmeAccountTableTests(unittest.TestCase):
    def test_account_table_covers_features_and_zero_account_path(self):
        readme = (Path(__file__).resolve().parents[1] / 'README.md').read_text()
        match = re.search(r'^## What needs which account\s*\n(.*?)(?=^## |\Z)',
                          readme, re.M | re.S)
        self.assertIsNotNone(match, 'missing account requirements section')
        rows = [line.casefold() for line in match.group(1).splitlines()
                if line.startswith('|')]
        self.assertTrue(any('account' in row and 'optional' in row for row in rows))
        for feature in ('quickstart', 'routing', 'meters', 'run-job',
                        'review', 'quota refresh', 'local model', 'stackwich', 'notch'):
            with self.subTest(feature=feature):
                self.assertTrue(any(feature in row for row in rows), feature)
        quickstart = next(row for row in rows if 'quickstart' in row)
        self.assertRegex(quickstart, r'\b(no account|none|no sign-in)\b')
