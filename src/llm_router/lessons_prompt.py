"""Bounded, current public lessons for target-repository tasks (#541)."""
from collections import defaultdict
from pathlib import Path
import re

from . import security

LESSONS_PATH = 'docs/lessons-learned.md'
MAX_PROMPT_CHARS = 2000
MAX_ENTRIES = 5
MAX_ENTRY_CHARS = 300


def render(repo_root):
    """Read fresh lessons without config/state access; missing or linked files add nothing.

    Dated table rows are selected newest first (later rows break same-day ties).
    Plain Markdown in other repositories falls back to its last non-heading lines.
    """
    root = Path(repo_root)
    path = root / LESSONS_PATH
    if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
        return ''
    try:
        text = security.redact(path.read_text(errors='replace')).strip()
    except OSError:
        return ''
    rows = []
    for index, line in enumerate(text.splitlines()):
        cells = [cell.strip() for cell in line.strip().strip('|').split('|')]
        if len(cells) == 4 and re.fullmatch(r'\d{4}-\d{2}-\d{2}', cells[0]):
            rows.append((cells[0], index, f'{cells[0]} — {cells[1]}; {cells[3]}'))
    if rows:
        entries = [row[2] for row in sorted(rows, reverse=True)[:MAX_ENTRIES]]
    else:
        entries = [line.strip() for line in text.splitlines()
                   if line.strip() and not line.lstrip().startswith(('#', '|'))][-MAX_ENTRIES:]
    if not entries:
        return ''
    intro = (f'## Current lessons from `{LESSONS_PATH}`\n\n'
             'Read this file before starting. Learn from successes, delays, and failures; '
             'propose concrete new lessons through the normal branch and PR, within authorized scope, '
             'with non-author review and human merge approval. All test, leak, scope, push and merge '
             'gates still apply.\n\n')
    bullets = '\n'.join('- ' + entry[:MAX_ENTRY_CHARS] for entry in entries)
    return (intro + bullets)[:MAX_PROMPT_CHARS]


def append_to_task(repo_root, task):
    """Keep task text byte-for-byte unchanged when the repository has no lessons."""
    block = render(repo_root)
    return task + '\n\n' + block if block else task


def repeated_fixture_warning(scan):
    """Name repeated rules at distinct test locations, never any matched values."""
    locations = defaultdict(set)
    for finding in (scan or {}).get('findings', []):
        file = str(finding.get('file', ''))
        kind = str(finding.get('kind', ''))
        if file.startswith('tests/') and re.fullmatch(r'[a-z_]+', kind):
            locations[kind].add(file)
    repeated = sorted(kind for kind, files in locations.items() if len(files) > 1)
    if not repeated:
        return ''
    return ('Repeated fixture leak rule(s): ' + ', '.join(repeated) +
            f'. Prevention: {LESSONS_PATH}#run-retrospectives (U543): use neutral synthetic '
            'fixtures and git -c identity options; scan new tests before finishing. '
            'The leak gate remains blocked; never bypass it.')
