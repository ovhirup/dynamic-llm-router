"""Hark reference plugin (#76): convert local dictation/meeting transcripts into DLR task files.

Hark (`com.harklabs.hark.mac`) is a local dictation and meeting transcription tool, never a coding
LLM worker. It plugs into DLR as an opt-in `input_source` and `context` plugin over `hark-mcp`.
"""
import os
from pathlib import Path
import re

from . import job_dispatch, security

MANIFEST = {
    'name': 'hark',
    'capabilities': ['input_source', 'context'],
    'transport': 'mcp_stdio',
    'command': ['hark-mcp'],
    'description': 'Hark local dictation and meeting transcription input source (never a coding worker).',
    'enabled': False,
    'permissions': ['read_transcripts'],
}

_HARK_VERIFIED = ('The change described in the Hark transcript (including any listed action items) is '
                  'implemented, and the repository test command passes with 0 skipped.')


def _slugify(text, limit=40):
    slug = re.sub(r'[^a-z0-9]+', '-', (text or '').lower()).strip('-')
    return (slug[:limit].rstrip('-') or 'hark-task')


def _redact(text, private_terms=None):
    out = security.redact(str(text))
    for term in private_terms or ():
        if term:
            out = re.sub(re.escape(str(term)), security.REDACTED, out, flags=re.I)
    return out


def _transcript_task_fields(record, private_terms=None):
    if not isinstance(record, dict):
        raise ValueError('transcript record must be a dict')
    raw_text = (record.get('transcript') or record.get('text') or '').strip()
    if not raw_text:
        raise ValueError('transcript record has no text')
    title = (record.get('title') or raw_text.splitlines()[0][:60]).strip('# ').strip() or 'Hark task'
    title = _redact(title, private_terms)
    body = _redact(raw_text, private_terms)
    source_id = _redact(str(record.get('source_id') or record.get('id') or 'local-dictation'), private_terms)
    recorded_at = _redact(str(record.get('recorded_at') or 'unspecified'), private_terms)
    actions = [_redact(str(item).strip(), private_terms)
               for item in (record.get('action_items') or []) if str(item).strip()]

    sections = [
        '## Source',
        '- Plugin: `hark` (`hark-mcp`, input_source)',
        f'- Transcript ID: `{source_id}`',
        f'- Recorded at: `{recorded_at}`',
        '',
        '## Goal',
        body,
    ]
    if actions:
        sections += ['', '## Action items'] + [f'- {item}' for item in actions]
    return title, '\n'.join(sections), _HARK_VERIFIED


def transcript_to_task(record, allowed_paths=None, private_terms=None):
    """Render a Hark dictation/meeting transcript dict into a redacted DLR markdown task string."""
    title, body, verified = _transcript_task_fields(record, private_terms=private_terms)
    return job_dispatch.render_task_file(title, body, verified, allowed_paths=allowed_paths)


def write_task_from_transcript(record, out_dir, allowed_paths=None, private_terms=None):
    """Write a 0600 markdown task file into `out_dir` from a Hark transcript record; returns Path."""
    title, body, verified = _transcript_task_fields(record, private_terms=private_terms)
    directory = Path(out_dir)
    directory.mkdir(parents=True, exist_ok=True)
    slug = _slugify(record.get('title') or (record.get('transcript') or record.get('text') or '')[:40])
    source_id = _slugify(str(record.get('source_id') or record.get('id') or ''), limit=16)
    filename = f'{slug}-{source_id}.md' if source_id and source_id != 'hark-task' else f'{slug}.md'
    path = directory / filename
    job_dispatch.write_task_file(path, title, body, verified, allowed_paths=allowed_paths)
    os.chmod(path, 0o600)
    return path