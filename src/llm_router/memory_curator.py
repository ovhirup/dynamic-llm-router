"""Deterministic, additive AGENTS.md curation; no model or configuration access."""
from datetime import date
import difflib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile

from . import security


def register(commands):
    parser = commands.add_parser('memory', help='Propose reviewable repository memory changes')
    actions = parser.add_subparsers(dest='memory_command', required=True)
    curate_cmd = actions.add_parser('curate', help='Print a unified AGENTS.md diff without model calls')
    curate_cmd.add_argument('--proposals', required=True, help='JSON list of memory proposals')
    curate_cmd.add_argument('--apply', action='store_true', help='also write permitted changes to AGENTS.md')


def _text(value):
    """One unbulleted, undated line; whitespace cannot inject Markdown sections."""
    value = ' '.join(value.split())
    value = re.sub(r'^[-*+]\s+', '', value)
    return re.sub(r'^\d{4}-\d{2}-\d{2}:\s*', '', value).strip()


def _entry_key(line):
    if re.match(r'^[-*+]\s+', line):
        return _text(line).casefold()
    return None


def _sections(lines):
    headings = [(i, line.strip()) for i, line in enumerate(lines) if line.startswith('## ')]
    sections = {}
    for pos, (start, heading) in enumerate(headings):
        name = heading.removeprefix('## ')
        if name not in ('Decisions', 'Open'):
            continue
        if name in sections:
            raise ValueError('duplicate memory section; needs approval')
        end = headings[pos + 1][0] if pos + 1 < len(headings) else len(lines)
        sections[name] = (start, end)
    return sections


def _append(body, line, newline):
    pos = len(body)
    while pos and not body[pos - 1].strip():
        pos -= 1
    if pos and not body[pos - 1].endswith('\n'):
        body[pos - 1] += newline
    body.insert(pos, line + newline)


def curate(original, proposals, *, today=None):
    """Return text, diff and indexed diagnostics; existing Decisions are immutable.

    The JSON schema is additive only. Extra fields or mutation kinds require
    human approval and never authorize edits or removals of a Decision.
    """
    if not isinstance(proposals, list):
        raise ValueError('proposals must be a JSON list')
    if any(security.find_secrets(original)):
        raise ValueError('AGENTS.md contains secret-shaped text; refusing to print or change it')
    lines = original.splitlines(keepends=True)
    sections = _sections(lines)
    bodies = {name: lines[start + 1:end] for name, (start, end) in sections.items()}
    for name in ('Decisions', 'Open'):
        bodies.setdefault(name, [])
    newline = '\r\n' if '\r\n' in original else '\n'
    stamp = (today or date.today()).isoformat()
    messages, accepted = [], []
    blocked = False
    for index, proposal in enumerate(proposals, 1):
        problem = None
        if not isinstance(proposal, dict):
            problem = 'rejected: proposal must be an object'
        elif set(proposal) - {'kind', 'text', 'reason'} or proposal.get('kind') not in ('decision', 'open'):
            problem = 'needs approval: only additive decision and open proposals are supported'
        elif not isinstance(proposal.get('text'), str) or not isinstance(proposal.get('reason', ''), str):
            problem = 'rejected: text and optional reason must be strings'
        else:
            text = _text(proposal['text'])
            if not text:
                problem = 'rejected: text must be nonempty'
            elif any(security.find_secrets(proposal['text'])) or any(security.find_secrets(text)) or \
                    any(security.find_secrets(proposal.get('reason', ''))):
                problem = 'rejected: secret-shaped text'
            else:
                accepted.append((index, proposal['kind'], text))
        if problem:
            blocked = True
            messages.append(f'proposal {index}: {problem}')

    decisions = {_entry_key(line) for line in bodies['Decisions']} - {None}
    # Settle Decisions first so a batch cannot also introduce a matching Open.
    ordered = [item for item in accepted if item[1] == 'decision']
    ordered.extend(item for item in accepted if item[1] == 'open')
    for index, kind, text in ordered:
        key = text.casefold()
        open_keys = {_entry_key(line) for line in bodies['Open']} - {None}
        if kind == 'decision' or key in decisions:
            if key in open_keys:
                bodies['Open'] = [line for line in bodies['Open'] if _entry_key(line) != key]
                messages.append(f'proposal {index}: move Open to Decisions')
            elif kind == 'open':
                messages.append(f'proposal {index}: move to Decisions; already settled')
            if key not in decisions:
                _append(bodies['Decisions'], f'- {stamp}: {text}', newline)
                decisions.add(key)
        elif key not in open_keys:
            bodies['Open'] = [line for line in bodies['Open'] if _entry_key(line) != 'nothing open.']
            _append(bodies['Open'], f'- {stamp}: {text}', newline)

    # Existing Open entries must be settled even when no proposal names them.
    remaining_open = []
    for line in bodies['Open']:
        if _entry_key(line) in decisions:
            messages.append('move Open to Decisions; already settled')
        else:
            remaining_open.append(line)
    bodies['Open'] = remaining_open

    for name, (start, end) in sorted(sections.items(), key=lambda item: item[1][0], reverse=True):
        if bodies[name] and not lines[start].endswith('\n'):
            lines[start] += newline
        lines[start + 1:end] = bodies[name]
    updated = ''.join(lines)
    for name in ('Decisions', 'Open'):
        if name not in sections and bodies[name]:
            if updated and not updated.endswith(newline):
                updated += newline
            if updated and not updated.endswith(newline * 2):
                updated += newline
            updated += f'## {name}{newline}{newline}' + ''.join(bodies[name])
    diff = ''.join(line if line.endswith('\n') else line + '\n\\ No newline at end of file\n'
                   for line in difflib.unified_diff(original.splitlines(keepends=True),
                                                     updated.splitlines(keepends=True),
                                                     fromfile='a/AGENTS.md', tofile='b/AGENTS.md'))
    return {'text': updated, 'diff': diff, 'messages': messages, 'ok': not blocked}


def curate_file(repo_root, proposals_path, *, apply=False, today=None):
    """Read proposals and AGENTS.md from an explicit root; write only on opt-in."""
    target = Path(repo_root) / 'AGENTS.md'
    if target.is_symlink() or not target.is_file():
        raise ValueError('AGENTS.md must be an existing regular file, not a symlink')
    try:
        original = target.read_bytes().decode('utf-8')
        proposals = json.loads(Path(proposals_path).read_text(encoding='utf-8'))
    except (OSError, UnicodeError, ValueError):
        raise ValueError('could not read AGENTS.md or valid proposals JSON') from None
    result = curate(original, proposals, today=today)
    if apply and result['text'] != original:
        mode = stat.S_IMODE(target.stat().st_mode)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode='wb', dir=target.parent,
                                             prefix=f'.{target.name}.', suffix='.tmp',
                                             delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(result['text'].encode('utf-8'))
                handle.flush()
                os.fchmod(handle.fileno(), mode)
                os.fsync(handle.fileno())
            temporary.replace(target)
            temporary = None
            # The replacement already succeeded; directory durability is best effort.
            try:
                flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0)
                directory = os.open(target.parent, flags)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            except OSError:
                pass
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    return result


def run(args):
    try:
        result = curate_file(Path.cwd(), args.proposals, apply=args.apply)
    except (OSError, ValueError):
        # Input and filesystem exceptions may contain private paths or raw JSON.
        print('memory curate: rejected; check proposals and regular AGENTS.md memory sections', file=sys.stderr)
        return 2
    print(result['diff'], end='')
    for message in result['messages']:
        print(message, file=sys.stderr)
    return 0 if result['ok'] else 1
