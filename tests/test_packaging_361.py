"""Packaging docs and wheel-install CI checks (Related: #361). Text only: no network, no build."""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / '.github' / 'workflows' / 'wheel-install.yml'


def _flat(text):
    return ' '.join(text.split())


def _run_lines(workflow):
    """Return the shell lines of every run step, block or single-line."""
    lines, block_indent = [], None
    for raw in workflow.splitlines():
        stripped = raw.strip()
        indent = len(raw) - len(raw.lstrip())
        if block_indent is not None:
            if stripped and indent <= block_indent:
                block_indent = None
            else:
                if stripped and not stripped.startswith('#'):
                    lines.append(stripped)
                continue
        match = re.match(r'-?\s*run:\s*(.*)$', stripped)
        if match:
            value = match.group(1).strip()
            if value in ('|', '>', '|-', '>-'):
                block_indent = indent
            elif value:
                lines.append(value)
    return lines


class PackagingNameClashDocsTests(unittest.TestCase):
    def _assert_clash_note(self, text, where):
        flat = _flat(text)
        self.assertIn('not yet on PyPI', flat, where)
        self.assertIn('repository URL', flat, where)
        self.assertRegex(flat, r'different project named `llm-router` exists on PyPI', where)
        self.assertIn('Both projects install the Python package `llm_router`.', flat, where)
        self.assertNotIn('commands overwrite each other', flat, where)
        self.assertRegex(flat, r'separate virtual environments', where)
        self.assertRegex(flat, r'pipx', where)
        self.assertRegex(flat, r"In DLR's own environment.*`dlr`", where)

    def test_readme_states_install_route_clash_and_separate_env_remedy(self):
        readme = (ROOT / 'README.md').read_text()
        install = readme.split('## Install', 1)[1].split('\n## ', 1)[0]
        self._assert_clash_note(install, 'README Install section')
        self.assertIn('sh examples/demo/setup.sh --quickstart /tmp/dlr-quickstart', readme)

    def test_setup_doc_states_install_route_clash_and_separate_env_remedy(self):
        self._assert_clash_note((ROOT / 'docs' / 'setup.md').read_text(), 'docs/setup.md')


class WheelInstallWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(WORKFLOW.is_file(), 'wheel-install workflow is missing')
        self.workflow = WORKFLOW.read_text()
        self.runs = _run_lines(self.workflow)

    def test_installs_built_wheel_not_source_tree(self):
        self.assertTrue(any(re.search(r'pip wheel \.|-m build', line) for line in self.runs), self.runs)
        installs = [line for line in self.runs if re.search(r'pip install\b', line)]
        self.assertTrue(installs, 'no pip install step')
        for line in installs:
            self.assertIn('.whl', line)
            self.assertNotRegex(line, r'pip install\s+(-e\s+)?\.(\s|$)')
            self.assertNotIn(' -e ', f' {line} ')
        self.assertTrue(any('python -m venv' in line for line in self.runs), 'no clean venv')

    def test_runs_on_linux_and_macos_with_entry_points_and_readme_quickstart(self):
        self.assertRegex(self.workflow, r'os:\s*\[ubuntu-latest,\s*macos-latest\]')
        for command in ('llm-router --version', 'dlr --version',
                        'sh examples/demo/setup.sh --quickstart /tmp/dlr-quickstart'):
            self.assertIn(command, self.runs)
        readme = (ROOT / 'README.md').read_text()
        quickstart = readme.split('## Quickstart', 1)[1].split('\n## ', 1)[0]
        block = quickstart.split('```sh', 1)[1].split('```', 1)[0]
        for command in filter(None, (line.strip() for line in block.splitlines())):
            self.assertIn(command, self.runs)

    def test_no_publish_step_or_secret(self):
        lowered = self.workflow.lower()
        for marker in ('secrets.', 'twine', 'pypi', 'publish', 'id-token'):
            self.assertNotIn(marker, lowered)

    def test_os_classifiers_match_jobs_and_identity_unchanged(self):
        pyproject = (ROOT / 'pyproject.toml').read_text()
        self.assertIn('"Operating System :: MacOS"', pyproject)
        self.assertIn('"Operating System :: POSIX :: Linux"', pyproject)
        self.assertRegex(pyproject, r'(?m)^name = "dynamic-llm-router"$')
        scripts = pyproject.split('[project.scripts]', 1)[1].split('\n[', 1)[0]
        self.assertIn('llm-router = "llm_router.cli:main"', scripts)
        self.assertIn('dlr = "llm_router.cli:main"', scripts)


if __name__ == '__main__':
    unittest.main()