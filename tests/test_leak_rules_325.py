"""Review verdicts must scan clean without hiding credential assignments."""
import unittest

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

    def test_existing_secret_shapes_remain_blocked_in_verdicts(self):
        for text, kind in test_leak_rules.SECRETS:
            for verdict in ('PASS', 'FAIL'):
                with self.subTest(kind=kind, verdict=verdict):
                    kinds = [found for found, _, _ in
                             security.find_secrets(verdict + ': checked ' + text)]
                    self.assertIn(kind, kinds)


if __name__ == '__main__':
    unittest.main()
