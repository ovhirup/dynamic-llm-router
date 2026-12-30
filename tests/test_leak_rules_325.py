"""Review verdicts must scan clean without hiding credential assignments."""
import unittest

import helpers  # noqa: F401  (bootstrap before importing llm_router)
from llm_router import security
import test_leak_rules


class VerdictRuleTests(unittest.TestCase):
    def test_review_verdict_prose_is_not_a_secret(self):
        for verdict in ('PASS', 'FAIL'):
            for criterion in ('criterion', 'focused tests passed', '<criterion>'):
                for separator in (': ', ':\t', ' : '):
                    text = verdict + separator + criterion
                    with self.subTest(verdict=verdict, criterion=criterion,
                                      separator=separator):
                        self.assertEqual(list(security.find_secrets(text)), [])
                        self.assertEqual(security.scan_text(text, []), [])
                        self.assertEqual(security.redact(text), text)

    def test_relative_test_commands_in_verdicts_are_not_secrets(self):
        for path in ('../src', './src', '../../src'):
            command = '='.join(('PYTHONPATH', path)) + ' python -m unittest'
            for quote in ('', '`', '"', "'"):
                for prefix in ('', 'PASS' + ': ', 'FAIL' + ': '):
                    text = prefix + quote + command + quote
                    with self.subTest(path=path, quote=quote, prefix=prefix):
                        self.assertEqual(list(security.find_secrets(text)), [])
                        self.assertEqual(security.redact(text), text)

    def test_credential_assignments_remain_blocked(self):
        value = 'synthetic-' + 'credential-325'
        for name, separator, quote in (
            ('PASSWORD', '=', ''),
            ('DB_PASS', ': ', ''),
            ('API_KEY', '=', ''),
            ('PASS', '=', ''),
            ('PASS', ':', ''),
            ('PASS', ': ', '"'),
            ('PASS', ': ', "'"),
            ('BYPASS', ': ', ''),
        ):
            text = name + separator + quote + value + quote
            with self.subTest(name=name, separator=separator, quote=quote):
                self.assertIn('env_assignment',
                              [kind for kind, _, _ in security.find_secrets(text)])
                self.assertNotIn(value, security.redact(text))

    def test_verdicts_do_not_hide_credentials_on_the_same_line(self):
        value = 'synthetic-' + 'credential-325'
        for verdict in ('PASS', 'FAIL'):
            text = verdict + ': checked ' + '='.join(('API_KEY', value))
            with self.subTest(verdict=verdict):
                self.assertIn('env_assignment',
                              [kind for kind, _, _ in security.find_secrets(text)])
                self.assertNotIn(value, security.redact(text))

    def _credential_values(self):
        # Built from pieces at runtime; no literal credential-looking text in the source.
        return (
            'synthetic-' + 'credential-345',
            'Zq8' + 'vR2mX' + 'p0Lk7' + 'Ws4n',
            'hunter' + '2' + 'synthetic',
            'Abc' + 'Def' + 'Ghi',
            'synthetic' + '_' + 'secret',
        )

    def _bare_pass_shapes(self, value):
        name = 'PASS'
        for prefix in ('', 'export '):
            for before in ('', ' '):
                for after in (' ', '\t', '  ', ' \t'):
                    yield prefix + name + before + ':' + after + value

    def test_unquoted_credential_after_bare_pass_colon_is_blocked(self):
        for value in self._credential_values():
            for line in self._bare_pass_shapes(value):
                with self.subTest(line=line):
                    kinds = [kind for kind, _, _ in security.find_secrets(line)]
                    self.assertIn('env_assignment', kinds)
                    self.assertNotIn(value, security.redact(line))

    def test_bare_pass_credential_blocked_in_multiline_and_mixed_text(self):
        for value in self._credential_values():
            for line in self._bare_pass_shapes(value):
                for text in (
                    'notes before\n' + line + '\nnotes after',
                    'PASS' + ': criterion\n' + line + '\n' + 'FAIL' + ': other criterion',
                    '- item one\n  ' + line + ' # trailing comment\n',
                    'summary: ok\n\n' + line,
                ):
                    with self.subTest(text=text):
                        kinds = [kind for kind, _, _ in security.find_secrets(text)]
                        self.assertIn('env_assignment', kinds)
                        self.assertNotIn(value, security.redact(text))

    def test_multiline_verdict_prose_and_commands_stay_clean(self):
        command = '='.join(('PYTHONPATH', '../src')) + ' python -m unittest'
        text = '\n'.join((
            'Review summary',
            'PASS' + ': criterion one holds',
            'PASS' + ':\tfocused tests passed',
            'FAIL' + ' : <criterion>',
            'PASS' + ': `' + command + '`',
            'PASS' + ': ' + command,
        ))
        self.assertEqual(list(security.find_secrets(text)), [])
        self.assertEqual(security.redact(text), text)

    def test_realistic_verdict_wording_and_relative_commands_stay_clean(self):
        # Shape check, not a copy of the fixture words. Includes a path with no dot prefix.
        relative = '='.join(('PYTHONPATH', 'src')) + ' python -m unittest'
        dotted = '='.join(('PYTHONPATH', '../src')) + ' python -m unittest'
        samples = (
            'PASS' + ': checks passed',
            'PASS' + ': suite looks good.',
            'PASS' + ': Looks good.',
            'PASS' + ':\ttests passed',
            'PASS' + ' : ship it',
            'FAIL' + ': needs work',
            'export ' + 'PASS' + ': checks passed',
            'export ' + 'PASS' + ': ' + dotted,
            'PASS' + ': ' + relative,
            'PASS' + ': `' + relative + '`',
            '\n'.join((
                'Review notes',
                'PASS' + ': checks passed.',
                'PASS' + ': ' + relative,
                'PASS' + ': `' + dotted + '`',
                'next line',
            )),
        )
        for text in samples:
            with self.subTest(text=text):
                self.assertEqual(list(security.find_secrets(text)), [])
                self.assertEqual(security.redact(text), text)

    def test_quoted_and_absolute_interpreter_paths_stay_blocked(self):
        # A quote, or a leading slash, is outside the relative-command exemption.
        relative = '='.join(('PYTHONPATH', '../' + 'abcd'))
        absolute = '='.join(('PYTHONPATH', '/tmp/' + 'abcd'))
        samples = (
            'PASS' + ': "' + relative + '"',
            'PASS' + ": '" + relative + "'",
            'PASS' + ': ' + absolute,
            'export ' + 'PASS' + ': ' + absolute,
        )
        for text in samples:
            with self.subTest(text=text):
                kinds = [kind for kind, _, _ in security.find_secrets(text)]
                self.assertIn('env_assignment', kinds)
                self.assertNotIn('abcd', security.redact(text))

    def test_existing_secret_shapes_remain_blocked_in_verdicts(self):
        for text, kind in test_leak_rules.SECRETS:
            for verdict in ('PASS', 'FAIL'):
                with self.subTest(kind=kind, verdict=verdict):
                    kinds = [found for found, _, _ in
                             security.find_secrets(verdict + ': checked ' + text)]
                    self.assertIn(kind, kinds)


if __name__ == '__main__':
    unittest.main()
