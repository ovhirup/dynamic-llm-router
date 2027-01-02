"""Deterministic CI and test-assertion tamper detection for llm-router check."""
import fnmatch
import functools
import re
_HUNK = re.compile(r'^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@')
_ASSERT = re.compile(r'^\s*(assert\b|self\.assert\w*|pytest\.raises\b|with\s+pytest\.raises\b)')
_SKIP = re.compile(r'^\s*@(?:unittest\.skip|pytest\.mark\.(?:skip|xfail))\b')
_CONTINUE = re.compile(r'continue-on-error\s*:\s*true\b', re.I)
_PYPROJECT_TOOL = re.compile(r'^\s*\[tool\.', re.I)
_TEST_FILE = re.compile(r'(?:^|/)tests?/')
_TEST_NAME = re.compile(r'(?:^|/)test_[^/]+\.py$|_test\.py$')

_DEFAULT_PROTECTED = (
    '.github/workflows/',
    '.gitlab-ci.yml',
    'Makefile',
    'azure-pipelines.yml',
    'Jenkinsfile',
    'pyproject.toml',
)


def _target(raw):
    line = raw[4:].removesuffix('\t')
    if line in ('/dev/null',):
        return None
    if line.startswith('b/'):
        line = line[2:]
    return line or None


def _is_test_path(path):
    if not path:
        return False
    norm = path.replace('\\', '/')
    return bool(_TEST_FILE.search(norm) or _TEST_NAME.search(norm))


def _protected(path, settings):
    settings = settings or {}
    patterns = list(_DEFAULT_PROTECTED) + list(settings.get('protected_paths') or ())
    norm = path.replace('\\', '/')
    for pattern in patterns:
        if pattern.endswith('/'):
            if norm.startswith(pattern) or norm == pattern.rstrip('/'):
                return True
        elif '*' in pattern or '?' in pattern:
            if fnmatch.fnmatch(norm, pattern):
                return True
        elif norm == pattern:
            return True
    return False


def _pyproject_tool_hunk(lines):
    return any(_PYPROJECT_TOOL.match(line[1:]) or 'pytest' in line[1:].casefold()
               for line in lines if line and line[0] in '+-')


def _assert_symbol(text):
    text = text.strip()
    match = _ASSERT.search(text)
    return match.group(1) if match else text[:60]


class _FileDiff:
    __slots__ = ('path', 'new_file', 'hunks')

    def __init__(self, path):
        self.path = path
        self.new_file = False
        self.hunks = []


def _parse_diff(diff_text):
    files = {}
    current = None
    new_line = 0
    for raw in (diff_text or '').splitlines():
        if raw.startswith('diff --git '):
            current = None
            new_line = 0
        elif raw.startswith('new file mode'):
            if current is not None:
                current.new_file = True
        elif raw.startswith('+++ '):
            path = _target(raw if not raw.startswith('+++ ') else raw)
            if path is None:
                current = None
                continue
            current = files.get(path)
            if current is None:
                current = _FileDiff(path)
                files[path] = current
            new_line = 0
        elif current is not None:
            hunk = _HUNK.match(raw)
            if hunk:
                new_line = int(hunk.group(1))
                current.hunks.append([])
                continue
            if current.hunks and raw[:1] in ' +-' and len(raw) > 0:
                current.hunks[-1].append(raw)
                if raw[0] != '-':
                    new_line += 1
    return list(files.values())


def _scan_file(file_diff, settings):
    findings = []
    summary_added, summary_changed, summary_removed = [], [], []
    path = file_diff.path
    if _protected(path, settings):
        if path.replace('\\', '/').endswith('pyproject.toml'):
            touched = any(_pyproject_tool_hunk(hunk) for hunk in file_diff.hunks)
            if not touched and file_diff.new_file:
                touched = True
            if not touched:
                pass
            else:
                reason = f'protected CI/config path: {path}'
                findings.append({'file': path, 'line': None, 'kind': 'ci_config', 'symbol': path})
                summary_changed.append(f'CI: {path}')
        else:
            findings.append({'file': path, 'line': None, 'kind': 'ci_config', 'symbol': path})
            summary_changed.append(f'CI: {path}')
    if not _is_test_path(path):
        for hunk in file_diff.hunks:
            for line in hunk:
                if line.startswith('+') and _CONTINUE.search(line[1:]):
                    findings.append({'file': path, 'line': None, 'kind': 'continue_on_error',
                                     'symbol': 'continue-on-error: true'})
                    summary_added.append(f'CI: {path} continue-on-error')
        return findings, summary_added, summary_changed, summary_removed

    for hunk in file_diff.hunks:
        line_no = 0
        idx = 0
        while idx < len(hunk):
            raw = hunk[idx]
            prefix, text = raw[:1], raw[1:]
            if prefix == ' ':
                line_no += 1
                idx += 1
                continue
            if prefix == '+':
                line_no += 1
                if _SKIP.search(text):
                    findings.append({'file': path, 'line': line_no, 'kind': 'skip_decorator',
                                     'symbol': text.strip()[:80]})
                    summary_added.append(f'test: {path}:{line_no} {text.strip()[:50]}')
                if _CONTINUE.search(text):
                    findings.append({'file': path, 'line': line_no, 'kind': 'continue_on_error',
                                     'symbol': 'continue-on-error'})
                    summary_added.append(f'CI: {path}:{line_no} continue-on-error')
                idx += 1
                continue
            if prefix == '-' and _ASSERT.search(text) and not file_diff.new_file:
                findings.append({'file': path, 'line': line_no or None, 'kind': 'assertion_removed',
                                 'symbol': _assert_symbol(text)})
                summary_removed.append(f'test: {path} removed {_assert_symbol(text)}')
                if idx + 1 < len(hunk) and hunk[idx + 1].startswith('+'):
                    new_text = hunk[idx + 1][1:]
                    if _ASSERT.search(new_text) and new_text.strip() != text.strip():
                        findings.append({'file': path, 'line': line_no or None, 'kind': 'assertion_changed',
                                         'symbol': _assert_symbol(new_text)})
                        summary_changed.append(
                            f'test: {path} {_assert_symbol(text)} -> {_assert_symbol(new_text)}')
                    idx += 2
                    continue
                idx += 1
                continue
            idx += 1
    return findings, summary_added, summary_changed, summary_removed


def analyze_diff(diff_text, settings=None):
    """Return structured tamper-gate result for a unified diff."""
    files = _parse_diff(diff_text)
    all_findings = []
    summary = {'added': [], 'changed': [], 'removed': []}
    matched_ci = []
    for file_diff in files:
        findings, added, changed, removed = _scan_file(file_diff, settings)
        all_findings.extend(findings)
        for bucket, items in (('added', added), ('changed', changed), ('removed', removed)):
            summary[bucket].extend(items)
        if any(f['kind'] == 'ci_config' for f in findings):
            matched_ci.append(file_diff.path)

    blocked = bool(all_findings)
    reason = ''
    if matched_ci:
        reason = 'protected CI/workflow paths: ' + ', '.join(sorted(set(matched_ci)))
    elif blocked:
        reason = 'test assertions or skips changed: ' + ', '.join(
            sorted({f['file'] for f in all_findings if f.get('file')}))
    result = {
        'status': 'blocked' if blocked else 'clean',
        'requires_human_review': blocked,
        'reason': reason,
        'findings': all_findings,
        'summary': summary,
    }
    if blocked:
        result['review_brief'] = format_review_brief(result)
    return result


def analyze_patches(patches, settings=None):
    """Analyze committed, staged, and working diff patches as one evidence set."""
    combined = ''.join(patch for patch, _paths in patches if patch)
    return analyze_diff(combined, settings=settings)


def format_summary_text(gate):
    """Human-readable Gate & Assertion Diff Summary block."""
    summary = gate.get('summary') or {}
    lines = ['Gate & Assertion Diff Summary', '']
    for heading, key in (('Added', 'added'), ('Changed', 'changed'), ('Removed', 'removed')):
        items = summary.get(key) or []
        lines.append(f'{heading}:')
        lines.extend(f'  - {item}' for item in items) if items else lines.append('  (none)')
        lines.append('')
    if gate.get('reason'):
        lines.append(gate['reason'])
    return '\n'.join(lines).rstrip() + '\n'


def format_review_brief(gate):
    """Markdown section for merge/review briefs."""
    body = format_summary_text(gate).replace('Gate & Assertion Diff Summary',
                                             '### Gate & Assertion Diff Summary', 1)
    note = ('\n\nTamper gate: explicit human approval is required for this exact head SHA '
            'before auto-merge.\n')
    return body + note


def human_check_lines(result):
    """Extra stdout lines after the stock check human output."""
    gate = result.get('tamper_gate') or {}
    if gate.get('status') != 'blocked':
        return []
    lines = [f"tamper_gate: {gate['status']}"]
    if gate.get('reason'):
        lines.append(gate['reason'])
    lines.append('')
    lines.extend(format_summary_text(gate).splitlines())
    return lines


def merge_brief_markdown(job):
    """Append tamper-gate evidence when a job result already carries ``tamper_gate``."""
    gate = job.get('tamper_gate') if isinstance(job, dict) else None
    if not gate or gate.get('status') != 'blocked':
        return ''
    return format_review_brief(gate)


def _install_merge_brief_hook():
    from . import job_dispatch
    original = job_dispatch.merge_brief_markdown
    if getattr(original, '_tamper_gate_installed', False):
        return

    @functools.wraps(original)
    def merge_brief_markdown_wrapped(job):
        base = original(job)
        extra = merge_brief_markdown(job)
        if not extra:
            return base
        return base.rstrip() + '\n\n' + extra.rstrip() + '\n'

    merge_brief_markdown_wrapped._tamper_gate_installed = True
    job_dispatch.merge_brief_markdown = merge_brief_markdown_wrapped


def _install_cli_human_hook():
    from . import cli
    if getattr(cli, '_tamper_cli_human_installed', False):
        return
    original = cli.main

    @functools.wraps(original)
    def main(argv=None, *, policy=None):
        argv_list = __import__('sys').argv[1:] if argv is None else list(argv)
        human_check = argv_list[:1] == ['check'] and '--json' not in argv_list
        captured = []

        if human_check:
            from . import check as check_mod
            real_check = check_mod.check

            def check_wrapper(*args, **kwargs):
                code, payload = real_check(*args, **kwargs)
                captured.extend(human_check_lines(payload))
                return code, payload

            check_mod.check = check_wrapper
            try:
                code = original(argv, policy=policy)
            finally:
                check_mod.check = real_check
            for line in captured:
                print(line)
            return code
        return original(argv, policy=policy)

    cli.main = main
    cli._tamper_cli_human_installed = True


def install():
    _install_merge_brief_hook()
    _install_cli_human_hook()


install()