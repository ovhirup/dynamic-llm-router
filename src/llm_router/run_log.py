"""Standalone, privacy-gated GitHub run logs (Related: #341).

No credentials, configuration, processes or network clients are accessed here.
The caller supplies a GitHub transport and any additional private terms.
"""
from dataclasses import dataclass
import re
from typing import Callable, Iterable, Sequence

from . import security


_EMAIL = re.compile(r"[\w.!#$%&'*+/=?^`{|}~+-]+@[\w.-]+", re.IGNORECASE)
_URL = re.compile(r'\b[a-z][a-z0-9+.-]*://[^\s<>]+', re.IGNORECASE)
_PATH = re.compile(r'''(?<!\w)(?:[a-z]:[\\/]|\\\\|~[/\\]|/(?!/))[^\s;,`<>"']*''',
                   re.IGNORECASE)
_SETUP = re.compile(
    r'\b(?:personal\s+(?:setup|account|machine|workstation)|setup|configuration|config|'
    r'hostname|username|account)\s*[:=]\s*[^;\n]*|'
    r'\b(?:my|personal)\s+(?:account|machine|workstation|setup)\b[^;\n]*', re.IGNORECASE,
)
_REPOSITORY = re.compile(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+')


class RunLogBlocked(ValueError):
    """The privacy scanner refused publication; no GitHub request was made."""


@dataclass(frozen=True)
class RunEntry:
    """Structured run outcome; reason is required even for failed or blocked jobs."""

    started_at: str
    worker: str
    job_id: str
    issues: Sequence[int | str]
    commit: str
    test_result: str
    outcome: str
    reason: str
    finished_at: str = ''


def _clean(value, private_terms):
    text = security.redact_lines(str(value))
    for pattern in (_URL, _PATH, _EMAIL, _SETUP):
        text = pattern.sub(security.REDACTED, text)
    for term in private_terms:
        text = re.sub(re.escape(term), lambda match: security.REDACTED, text, flags=re.IGNORECASE)
    return ' '.join(text.split())


def _render(entry, private_terms):
    required = (entry.started_at, entry.worker, entry.job_id, entry.commit,
                entry.test_result, entry.reason)
    if any(not isinstance(value, str) or not value.strip() for value in required):
        raise ValueError('Run log metadata and reason must be non-empty strings')
    if entry.outcome not in ('finished', 'failed', 'blocked'):
        raise ValueError('Run log outcome must be finished, failed or blocked')
    if isinstance(entry.issues, (str, bytes)):
        raise ValueError('Run log issues must be a sequence of issue references')
    issues = ', '.join('#' + str(issue).lstrip('#') for issue in entry.issues) or 'none'
    fields = (
        ('Started', entry.started_at), ('Worker', entry.worker), ('Job id', entry.job_id),
        ('Issues', issues), ('Commit', entry.commit), ('Tests', entry.test_result),
        ('Outcome', entry.outcome), ('Finished', entry.finished_at or 'not recorded'),
        ('Reason', entry.reason),
    )
    return '## Run entry\n' + '\n'.join(
        f'- **{label}:** {_clean(value, private_terms)}' for label, value in fields
    ) + '\n'


def _issue_number(issue):
    number = issue['number']
    if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
        raise ValueError('GitHub returned an invalid issue number')
    return number


def write_run_log(repository: str, title: str, entry: RunEntry, github: Callable,
                  *, private_terms: Iterable[str] = ()) -> int:
    """Open/reuse one issue by exact sanitized title and append a sanitized entry.

    ``github(method, path, **kwargs)`` returns decoded JSON. GET requests use
    ``params`` and POST requests use ``json``. Paths start with ``/repos/``.
    Issue listing must honor state, page and per_page; this function paginates
    through all states and ignores pull requests. A new issue's body holds the
    first entry; subsequent entries are comments, including on closed issues.

    Redaction and security.scan_text cover the final title and body before even
    looking up an issue. A scan hit raises RunLogBlocked with a fixed message,
    without returning finding text or making any GitHub call. Transport errors
    propagate so the caller can report/retry them. Concurrent writers require
    caller serialization; title lookup and creation are not atomic in GitHub.
    """
    if not isinstance(repository, str) or not _REPOSITORY.fullmatch(repository):
        raise ValueError('Repository must be an owner/name identifier')
    if not isinstance(title, str) or not title.strip():
        raise ValueError('Run log title must be a non-empty string')
    terms = tuple(term for term in private_terms if isinstance(term, str) and term)
    clean_title = _clean(title, terms)
    body = _render(entry, terms)
    if security.scan_text(clean_title + '\n' + body, terms):
        raise RunLogBlocked('Run log publication blocked by privacy scan')

    path = f'/repos/{repository}/issues'
    page = 1
    while True:
        issues = github('GET', path, params={'state': 'all', 'per_page': 100, 'page': page})
        for issue in issues:
            if 'pull_request' not in issue and issue.get('title') == clean_title:
                number = _issue_number(issue)
                github('POST', f'{path}/{number}/comments', json={'body': body})
                return number
        if len(issues) < 100:
            created = github('POST', path, json={'title': clean_title, 'body': body})
            return _issue_number(created)
        page += 1
