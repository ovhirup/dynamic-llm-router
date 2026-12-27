"""Live jobs feed for DLR Notch (#99): see every worker's running and recent jobs.

Scans `<state_dir>/logs/jobs/*.json`, `<state_dir>/worktrees/*` (in-flight jobs without a finished
JSON yet), and `<state_dir>/logs/task-output/*.log` to build a redacted, lightweight feed:
  - `job_id`, `repo`, `task`, `worker`, `workers`, `hops` (inline failover switches), `attempt`,
    `started_at`, `finished_at`, `elapsed_seconds`, `state` (`running` / `testing` / `committing` /
    `failed` / `done`), `branch`, `commit`, `log_path`, and `preview` (last 3 redacted output lines).
  - Splits jobs into `running`, `recent` (finished within 30 minutes), and `history`.
  - Never includes secrets or private terms in `preview` or metadata: every string goes through `clean_text`
    (`normalize_text`, then `mask_text`) before it is clipped or output. `emit_feed_json` checks the data
    again before `json.dumps`, because a key and a value can form a secret only once they are joined.
  - Which stamp a job owns is a router record under the jobs directory (`stamps/<job_id>.json`), or
    `output_stamp` on the saved job. `<stamp>-job.json` claims only reserve a stamp; their contents never
    choose a lane. Records are ignored when that directory, the output directory, and the worktree root
    are not pairwise separate.
    A missing record uses the stamp in the job id when that cannot belong to another job, and otherwise
    an empty lane.
  - A running job's `preview` comes from its newest `<stamp>-a<N>-<worker>.events.jsonl` live events file
    (#288) when one exists, as `"<kind>: <text>"` lines; otherwise from the output log as before.
  - A job's workers, hops and attempt come from `worker_chain` over its worker logs, events files and
    allocation sidecar. Worker names must match `_WORKER`; every file is read with `read_bounded`.
"""
from datetime import datetime, timezone
import functools
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import unicodedata

from . import allocation_dispatch, config, security, task_dispatch as td, worker_events

RECENT_WINDOW_SECONDS = 30 * 60
STALE_IN_FLIGHT_SECONDS = 6 * 3600
TESTS_SETTLED_SECONDS = 15
PREVIEW_LINES = 3
_MASK_PASSES = 4
TAIL_BYTES = 8192
CLAIM_BYTES = 4096
SIDECAR_BYTES = 256 * 1024
JOB_BYTES = 16 << 20

# Worker output is untrusted. One pipeline cleans every feed string, in this order: `normalize_text` removes
# escape sequences, control, format and surrogate characters and collapses whitespace; then `mask_text` masks
# secrets and private terms on the cleaned text, so no invisible character can hide a term from the mask.
_ESCAPES = re.compile(r'\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b\[[0-?]*[ -/]*[@-~]|\x1b[@-_]?')
_IGNORABLE = re.compile('[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180d\u3164\ufe00-\ufe0f\uffa0\U000e0100-\U000e01ef]')


def normalize_text(text):
    """One safe line: escapes removed; Cc, Cf and Cs characters removed except whitespace; default-ignorable
    characters removed; whitespace runs collapsed. Idempotent."""
    text = _ESCAPES.sub('', '' if text is None else str(text))
    kept = ''.join(ch for ch in text if ch.isspace() or unicodedata.category(ch) not in ('Cc', 'Cf', 'Cs'))
    return ' '.join(_IGNORABLE.sub('', kept).split())


# Look-alikes: letters from other scripts that read as a Latin letter. Matching folds them (after NFKC, which
# maps fullwidth and other compatibility forms) so `ＡＣＭＥ` or `acmе` with a Cyrillic `е` still hits the
# term `acme`. This is a small table of common cases, not full confusables coverage.
_LOOKALIKES = {
    **dict(zip('аеорсхіјѕукмтнв', 'aeopcxijsykmthb')),  # Cyrillic
    **dict(zip('АЕОРСХІЈЅУКМТНВ', 'AEOPCXIJSYKMTHB')),
    **dict(zip('οαερντικυ', 'oaepvtiku')),  # Greek
    **dict(zip('ΑΒΕΖΗΙΚΜΝΟΡΤΥΧ', 'ABEZHIKMNOPTYX')),
}


def _fold_char(char):
    return ''.join(_LOOKALIKES.get(c, c) for c in unicodedata.normalize('NFKC', char))


def _fold_text(text):
    """`(folded, origin)`: `text` with each character NFKC-folded and look-alikes mapped to Latin letters.
    `origin[i]` is the index in `text` of the character that produced `folded[i]`."""
    folded, origin = [], []
    for index, char in enumerate(text):
        piece = _fold_char(char)
        folded.append(piece)
        origin.extend([index] * len(piece))
    return ''.join(folded), origin


def _sub_term(pattern, part):
    """`part` with each match of `pattern` on its folded form replaced by `security.REDACTED`.

    The original characters are replaced, so no partial term is left behind. Plain ASCII skips folding."""
    if part.isascii():
        return pattern.sub(security.REDACTED, part)
    folded, origin = _fold_text(part)
    out, last = [], 0
    for match in pattern.finditer(folded):
        start, end = origin[match.start()], origin[match.end() - 1] + 1
        if start < last:
            start = last
        out.append(part[last:start])
        out.append(security.REDACTED)
        last = max(last, end)
    out.append(part[last:])
    return ''.join(out)


@functools.lru_cache(maxsize=256)
def _term_patterns(terms):
    """One case-insensitive pattern per private term; its words may be separated by any whitespace run."""
    patterns = []
    for term in terms:
        words = _fold_text(normalize_text(term))[0].split()
        if words:
            patterns.append(re.compile(r'\s+'.join(re.escape(word) for word in words), re.IGNORECASE))
    return tuple(patterns)


def mask_text(text, terms=()):
    """`text` with secrets (`security.redact`) and every private term replaced by `security.REDACTED`.

    Secrets are masked before terms. A term pattern is applied only between existing placeholders, once
    per pattern per pass, so a term that occurs inside `security.REDACTED` is not replaced again.
    Replacing a term can join with the characters beside it and form a new secret-shaped span, so the two
    steps repeat until the line stops changing, at most `_MASK_PASSES` times."""
    patterns = _term_patterns(tuple(term for term in (terms or ()) if term))
    for _ in range(_MASK_PASSES):
        cleaned = security.redact(text)
        for pattern in patterns:
            cleaned = security.REDACTED.join(
                _sub_term(pattern, part) for part in cleaned.split(security.REDACTED))
        if cleaned == text:
            return cleaned
        text = cleaned
    return text


def final_mask(text, terms=()):
    """`mask_text` for a string assembled after per-field cleaning. A second call is a no-op.

    Joining two watch lanes can create a secret or a private term that no single field contained.
    Serialised JSON is not masked here: `emit_feed_json` does that on the data, so the text stays valid."""
    return mask_text('' if text is None else str(text), terms)


def _json_text(value):
    """`value` as a JSON token, with non-ASCII left as itself.

    The default `json.dumps` writes `é` as `\\u00e9`. That escape is long enough for an assignment such as
    `TOKEN=é` to look like a secret, which it is not."""
    return json.dumps(value, ensure_ascii=False)


def _secret_shaped(text):
    return security.redact(text) != text


def _masked_dict_key(key, taken):
    """`key`, or `security.REDACTED` when the key is secret-shaped raw or as a JSON token.

    A second key that collapses to a name already stored gets `-2`, then `-3`, and so on, so the entry
    is kept."""
    if isinstance(key, str) and (_secret_shaped(key) or _secret_shaped(_json_text(key))):
        key = security.REDACTED
    if not isinstance(key, str) or key not in taken:
        return key
    number = 2
    while f'{key}-{number}' in taken:
        number += 1
    return f'{key}-{number}'


def _mask_json_value(value, depth=0):
    """Replace strings that are secret-shaped on their own or once they are JSON-encoded.

    A dict value is also replaced when `json.dumps(key) + ': ' + json.dumps(value)` is secret-shaped, which
    is how a `password` key and a plain value become a credential only in the document. A string key gets
    the same check as a string value. The whole string becomes `security.REDACTED`. Rewriting the encoded
    text would delete escape characters and leave JSON that does not parse."""
    if depth > _MAX_DEPTH:
        return security.REDACTED
    if isinstance(value, str):
        if _secret_shaped(value) or _secret_shaped(_json_text(value)):
            return security.REDACTED
        return value
    if isinstance(value, list):
        return [_mask_json_value(item, depth + 1) for item in value]
    if isinstance(value, dict):
        masked = {}
        for key, item in value.items():
            stored = _masked_dict_key(key, masked)
            if (isinstance(key, str) and isinstance(item, str)
                    and _secret_shaped(_json_text(key) + ': ' + _json_text(item))):
                masked[stored] = security.REDACTED
            else:
                masked[stored] = _mask_json_value(item, depth + 1)
        return masked
    return value


def emit_feed_json(feed, indent=2):
    """The feed as JSON. A secret created by pairing a key with a value is removed from the data first.

    Private terms are not applied here. Values were already cleaned, and a term equal to a schema key
    (`text`, `worker`, `events`) must not be rewritten or readers such as `watch` break. The result parses,
    `security.find_secrets` finds nothing in it, and emitting the parsed value again is the same text."""
    return json.dumps(_mask_json_value(feed), indent=indent, ensure_ascii=False)


def clean_text(text, terms=()):
    """The one cleaning pipeline for feed strings: `mask_text(normalize_text(text), terms)`."""
    return mask_text(normalize_text(text), terms)


# Dicts whose KEYS come from a sidecar (worker names) rather than from the feed's own schema.
_UNTRUSTED_KEYS = ('excluded', 'scores', 'reasons')
_MAX_DEPTH = 32


def clean_obj(value, terms=(), _keys=False, _depth=0):
    """`clean_text` on every string in `value`, inside lists and dict values; other values are unchanged.

    The feed's own keys are never rewritten (a private term equal to a field name must not break readers).
    Keys are cleaned only in the dicts directly under `excluded`, `scores` and `reasons`, whose keys come
    from a sidecar. Anything nested deeper than any real feed is replaced, so a crafted file cannot exhaust
    the stack."""
    if _depth > _MAX_DEPTH:
        return security.REDACTED
    if isinstance(value, str):
        return clean_text(value, terms)
    if isinstance(value, list):
        return [clean_obj(item, terms, False, _depth + 1) for item in value]
    if isinstance(value, dict):
        return {(clean_text(key, terms) if _keys and isinstance(key, str) else key):
                clean_obj(item, terms, key in _UNTRUSTED_KEYS, _depth + 1) for key, item in value.items()}
    return value


def _clip(text, limit):
    return text if len(text) <= limit else text[:limit - 1] + '…'


_MAX_LINKS = 8


def _open_dir_nofollow(path):
    """fd of the directory at `path`, or None. Every component is opened `O_NOFOLLOW` from `/` with `dir_fd`.

    A symlink anywhere in the path is refused, except one owned by root (such as `/var` or `/tmp` on macOS),
    which only the system can create and is followed at most `_MAX_LINKS` times. A link the router's own user
    can create, which is all a worker can make, is never followed."""
    parts = list(Path(os.path.abspath(str(path))).parts[1:])
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, 'O_CLOEXEC', 0)
    try:
        fd = os.open('/', flags)
    except OSError:
        return None
    links = 0
    while parts:
        name = parts.pop(0)
        if name in ('', '.'):
            continue
        try:
            child = os.open(name, flags, dir_fd=fd)
        except OSError:
            child = None
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode) and info.st_uid == 0 and links < _MAX_LINKS:
                    target = os.readlink(name, dir_fd=fd)
                    links += 1
                    if target.startswith('/'):
                        os.close(fd)
                        fd = os.open('/', flags)
                    parts = [p for p in target.split('/') if p] + parts
                    continue
            except OSError:
                pass
            os.close(fd)
            return None
        os.close(fd)
        fd = child
    return fd


def dir_is_safe(path):
    """True when `path` is a directory reached without following a symlink the router's user could have made."""
    fd = _open_dir_nofollow(path)
    if fd is None:
        return False
    os.close(fd)
    return True


def read_bounded(path, limit=TAIL_BYTES):
    """`(last <= limit bytes, truncated)` of a regular file, or None.

    Never follows a symlink and never blocks: a FIFO, device, directory or link at `path` gives None. At most
    `limit` bytes are read even if the file grows while it is being read. Every directory on the way is opened
    with `O_NOFOLLOW` through a directory fd (`_open_dir_nofollow`), so a symlinked parent gives None too, apart
    from root-owned system links. Content still passes `clean_text`."""
    path = Path(os.path.abspath(str(path)))
    dir_fd = _open_dir_nofollow(path.parent)
    if dir_fd is None:
        return None
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, 'O_CLOEXEC', 0),
                     dir_fd=dir_fd)
    except OSError:
        return None
    finally:
        os.close(dir_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None
        truncated = info.st_size > limit
        if truncated:
            os.lseek(fd, info.st_size - limit, os.SEEK_SET)
        chunks, remaining = [], limit
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b''.join(chunks), truncated
    except OSError:
        return None
    finally:
        os.close(fd)

# An output stamp is the job's start second, plus `-N` when another job claimed that second first (#288).
_STAMP = r'\d{8}-\d{6}(?:-\d+)?'
_STAMP_RE = re.compile('^' + _STAMP + '$')
# Attribution lives here, under the jobs directory: not the output directory (the worker writes logs and
# events there) and not the job's worktree. Claim files stay in the output directory for reservation only.
STAMP_RECORD_DIR = 'stamps'
_ID_RE = re.compile(r'^(?P<repo>.+)-(?P<stamp>\d{8}-\d{6})(?:-\d+)?$')
_LOG_RE = re.compile(r'^(?P<stamp>' + _STAMP + r')-a(?P<attempt>\d+)-(?P<tail>.+)\.log$')
_JOB_STAMP_RE = re.compile(r'^(?P<stamp>' + _STAMP + r')-job\.json$')
_WORKER = r'[a-z][a-z0-9_-]{0,31}'
_WORKER_RE = re.compile(_WORKER)


def _parse_ts(value):
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _stamp_to_dt(stamp, zone=timezone.utc):
    try:
        return datetime.strptime(str(stamp)[:15], '%Y%m%d-%H%M%S').replace(tzinfo=zone)
    except ValueError:
        return None


def parse_output_log_name(filename):
    """Parse `<YYYYMMDD-HHMMSS>[-N]-a<N>-<worker>.log` or `...-tests.log`."""
    match = _LOG_RE.match(str(filename or ''))
    if not match:
        return None
    tail = match.group('tail')
    is_tests = tail == 'tests' or tail.endswith('-tests')
    return {
        'stamp': match.group('stamp'),
        'attempt': int(match.group('attempt')),
        'worker': None if is_tests else tail,
        'is_tests': is_tests,
    }


def tail_preview(log_path, lines_count=PREVIEW_LINES, private_terms=None):
    """Read and redact the last `lines_count` non-empty lines from `log_path` (at most final 8 KB)."""
    if not log_path:
        return []
    got = read_bounded(Path(log_path))
    if got is None:
        return []
    raw_lines = got[0].decode('utf-8', 'replace').splitlines()
    if got[1] and raw_lines:
        raw_lines = raw_lines[1:]
    cleaned = []
    for line in raw_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith(('--- stdout', '--- stderr', '$ exit=')):
            continue
        line = clean_text(stripped, private_terms)[:200]
        if line:
            cleaned.append(line)
    return cleaned[-max(1, int(lines_count)):]


_EVENTS_RE = re.compile(r'^(?P<stamp>' + _STAMP + r')-a(?P<attempt>\d+)-(?P<worker>' + _WORKER + r')\.events\.jsonl$')


def _events_files(out_dir, stamp):
    """`(attempt, worker, path, mtime)` of each regular `<stamp>-a<N>-<worker>.events.jsonl`, by name."""
    files = []
    if not stamp or not Path(out_dir).is_dir():
        return files
    for path in sorted(Path(out_dir).glob(f'{stamp}-a*.events.jsonl')):
        match = _EVENTS_RE.match(path.name)
        if not match or match.group('stamp') != stamp:
            continue
        try:
            info = path.lstat()
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            files.append((int(match.group('attempt')), match.group('worker'), path, info.st_mtime))
    return files


def latest_events_file(out_dir, stamp):
    """Newest `<stamp>-a<N>-<worker>.events.jsonl` (#288 live events) for a job stamp, or None."""
    best = None
    for attempt, _worker, path, mtime in _events_files(out_dir, stamp):
        key = (attempt, mtime)
        if best is None or key > best[0]:
            best = (key, path)
    return best[1] if best else None


def live_preview(out_dir, stamp, private_terms=None, lines_count=PREVIEW_LINES):
    """`"<kind>: <text>"` lines from a running job's newest events file, or [] when it has none."""
    path = latest_events_file(out_dir, stamp)
    if not path:
        return []
    shown = [f'{record["kind"]}: {record["text"]}' for record in _event_records(path, private_terms or ())]
    return shown[-max(1, int(lines_count)):]


TIMELINE_EVENTS = 20
NOW_LIMIT = 120
_NOW_VERBS = {'command': 'running ', 'test': 'testing ', 'edit': 'editing ', 'message': 'says ',
              'error': 'error: ', 'raw': 'output: '}


def read_claims(out_dir):
    """`[(stamp, job_id or None)]` for every `<stamp>-job.json` claim `run_job` made (#288). A claim that cannot
    be read, is truncated, or names no job gives `None` as its job id; its stamp still counts as claimed."""
    claims = []
    out_dir = Path(out_dir)
    if not out_dir.is_dir():
        return claims
    found = []
    for path in out_dir.glob('*-job.json'):
        match = _JOB_STAMP_RE.match(path.name)
        if match:
            stamp = match.group('stamp')
            found.append(((stamp[:15], int(stamp[16:] or 1)), stamp, path))
    for _, stamp, path in sorted(found):
        got = read_bounded(path, CLAIM_BYTES)
        job_id = None
        if got is not None and not got[1]:
            try:
                data = json.loads(got[0].decode('utf-8', 'replace'))
                job_id = data.get('job_id') if isinstance(data, dict) else None
            except (ValueError, RecursionError):
                job_id = None
        claims.append((stamp, job_id if isinstance(job_id, str) and job_id else None))
    return claims


def _claimed_stamps(claims):
    """`{job_id: stamp}` from one read of the claims. A job id named by two or more claims maps to None."""
    stamps = {}
    for stamp, job_id in claims:
        if job_id:
            stamps[job_id] = None if job_id in stamps else stamp
    return stamps


def job_output_stamps(out_dir):
    """`{job_id: output stamp}` from claim files. Reservation bookkeeping only: the feed does not use it.

    A claim's contents are writable with the output directory, so they must not decide which lane shows
    which events. `read_stamp_records` is that map."""
    return _claimed_stamps(read_claims(out_dir))


def _stamp_record_path(jobs_dir, job_id):
    if (not isinstance(job_id, str) or not job_id or job_id in ('.', '..')
            or any(char in job_id for char in '/\\') or Path(job_id).name != job_id):
        return None
    return Path(jobs_dir) / STAMP_RECORD_DIR / f'{job_id}.json'


def write_stamp_record(jobs_dir, job_id, stamp):
    """Record that `job_id` owns `stamp`, where the worker cannot write it. Returns the path, or None.

    The file is `<jobs_dir>/stamps/<job_id>.json`. The worker's cwd is the worktree and its logs go to the
    output directory; neither is this path. An unsafe id or a stamp that is not an output stamp is refused."""
    path = _stamp_record_path(jobs_dir, job_id)
    if path is None or not isinstance(stamp, str) or not _STAMP_RE.fullmatch(stamp):
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, 'w') as handle:
        json.dump({'job_id': job_id, 'output_stamp': stamp}, handle)
        handle.write('\n')
    os.chmod(path, 0o600)
    return path


def delete_stamp_record(jobs_dir, job_id):
    path = _stamp_record_path(jobs_dir, job_id)
    if path is None:
        return
    try:
        path.unlink()
    except OSError:
        pass


def read_stamp_records(jobs_dir):
    """`{job_id: stamp}` written by `write_stamp_record`. Unreadable, truncated, or mismatched records are skipped."""
    records = {}
    directory = Path(jobs_dir) / STAMP_RECORD_DIR
    if not directory.is_dir():
        return records
    for path in directory.glob('*.json'):
        got = read_bounded(path, CLAIM_BYTES)
        if got is None or got[1]:
            continue
        try:
            data = json.loads(got[0].decode('utf-8', 'replace'))
        except (ValueError, RecursionError):
            continue
        if not isinstance(data, dict):
            continue
        job_id, stamp = data.get('job_id'), data.get('output_stamp')
        if job_id != path.stem or not isinstance(stamp, str) or not _STAMP_RE.fullmatch(stamp):
            continue
        records[job_id] = stamp
    return records


def _casefold_parts(path):
    """Resolved path as NFC, case-folded components. Letter case is not a different directory."""
    folded = unicodedata.normalize('NFC', str(Path(path).resolve())).casefold()
    return Path(folded).parts


def _casefold_prefix(left, right):
    """True when one case-folded path equals the other or is a component-wise prefix of it."""
    a, b = _casefold_parts(left), _casefold_parts(right)
    if len(a) > len(b):
        a, b = b, a
    return a == b[:len(a)]


def _dir_identity(path):
    """`(st_dev, st_ino)` of `path`, following links the way `os.path.samefile` does, or None."""
    try:
        info = os.stat(path)
    except OSError:
        return None
    return (info.st_dev, info.st_ino)


def _nearest_identity(path):
    """Identity of `path` when it exists, otherwise of the nearest existing ancestor."""
    current = Path(path)
    while True:
        identity = _dir_identity(current)
        if identity is not None:
            return identity
        parent = current.parent
        if parent == current:
            return None
        current = parent


def _ancestor_identities(path):
    """Identities of `path`, when it exists, and of every existing ancestor."""
    found = set()
    current = Path(path)
    while True:
        identity = _dir_identity(current)
        if identity is not None:
            found.add(identity)
        parent = current.parent
        if parent == current:
            return found
        current = parent


def _same_existing_directory(left, right):
    """True when one path's nearest existing directory is the other path or an existing ancestor of it."""
    left_id, right_id = _nearest_identity(left), _nearest_identity(right)
    if left_id is None or right_id is None:
        return False
    return left_id in _ancestor_identities(right) or right_id in _ancestor_identities(left)


def _paths_overlap(left, right):
    """True when either path is the other or contained in it, including another spelling of that path.

    A case-folded component prefix counts, and so does the same directory by device and inode. An extra
    overlap only makes the feed ignore stamp records."""
    left, right = Path(left).resolve(), Path(right).resolve()
    if left.is_relative_to(right) or right.is_relative_to(left):
        return True
    if _casefold_prefix(left, right):
        return True
    return _same_existing_directory(left, right)


def _stamp_records_untrusted(jobs_dir, output_dir, worktree_root):
    """True when `jobs_dir/stamps`, the output directory, or the worktree root overlap.

    The worker can write the output directory and the worktree. A stamp record inside either is not
    router-owned, and neither is a layout where those two directories are the same tree. The feed then
    ignores records and uses the job-id rule, which is empty when that stamp could belong to someone else."""
    stamps = Path(jobs_dir) / STAMP_RECORD_DIR
    paths = (stamps, output_dir, worktree_root)
    return any(_paths_overlap(paths[i], paths[j]) for i in range(len(paths)) for j in range(i + 1, len(paths)))


def _job_stamp(job_id, owned, recorded=None, peers=()):
    """The output stamp a job's files use, or '' when naming one could show another job's events.

    A stamp saved on the job wins, then the router record in `owned` (`{job_id: stamp}`). Claim files are
    not consulted. Otherwise the stamp embedded in the job id is used only when no record gives that stamp
    to someone else and no other job without a record embeds it. Ambiguity is an empty lane."""
    if isinstance(recorded, str) and recorded:
        return recorded if _STAMP_RE.fullmatch(recorded) else ''
    theirs = owned.get(job_id) if isinstance(owned, dict) else None
    if isinstance(theirs, str) and _STAMP_RE.fullmatch(theirs):
        return theirs
    match = _ID_RE.match(job_id or '')
    stamp = match.group('stamp') if match else ''
    if not stamp:
        return ''
    if any(owner != job_id and their == stamp for owner, their in (owned or {}).items()):
        return ''
    for peer in peers:
        if peer == job_id or (owned and peer in owned):
            continue
        peer_match = _ID_RE.match(peer or '')
        if peer_match and peer_match.group('stamp') == stamp:
            return ''
    return stamp


def _event_records(path, private_terms=(), tail_bytes=TAIL_BYTES):
    """Events from the last `tail_bytes` of one events file, re-redacted."""
    got = read_bounded(path, tail_bytes)
    if got is None:
        return []
    lines = got[0].decode('utf-8', 'replace').splitlines()
    if got[1] and lines:
        lines = lines[1:]
    records = []
    for line in lines:
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(event, dict) and event.get('kind') in worker_events.KINDS:
            text = _clip(clean_text(event.get('text', ''), private_terms), worker_events.TEXT_LIMIT)
            records.append({'ts': str(event.get('ts') or ''), 'kind': event['kind'], 'text': text})
    return records


def job_events(out_dir, stamp, private_terms=(), limit=TIMELINE_EVENTS):
    """A job's last `limit` live events, oldest first, across every attempt and failover worker."""
    collected = []
    for order, (attempt, worker, path, _mtime) in enumerate(_events_files(out_dir, stamp)):
        for index, record in enumerate(_event_records(path, private_terms)):
            collected.append(((attempt, record['ts'], order, index),
                              {'ts': record['ts'], 'worker': worker, 'attempt': attempt,
                               'kind': record['kind'], 'text': record['text']}))
    collected.sort(key=lambda item: item[0])
    return [event for _, event in collected][-max(1, int(limit)):]


def now_line(events, state):
    """One line on what a running job is doing now, from its newest event, or None."""
    if state == 'testing':
        return 'running tests'
    if not events:
        return None
    last = events[-1]
    text = 'finished' if last['kind'] == 'done' else _NOW_VERBS.get(last['kind'], 'output: ') + last['text']
    return _clip(text, NOW_LIMIT)


def _gate(state, detail='', **extra):
    return {'state': state, 'detail': detail, **extra}


def running_gates(state):
    """Gates of a job still in flight. Only tests are visible live; the rest land with the job's result."""
    later = 'when the job ends'
    if state == 'testing':
        tests = _gate('running', 'tests running')
    elif state == 'committing':
        tests = _gate('pending', 'tests finished; result ' + later)
    else:
        tests = _gate('pending', 'after the worker finishes')
    return {'tests': tests, 'leak_check': _gate('pending', later), 'review': _gate('pending', later),
            'approval': _gate('pending', later)}


def finished_gates(data, policy, approvals, now=None):
    """Gates of a finished job, read-only from its job JSON and the existing pr_gate state."""
    from . import pr_gate
    tests_status = data.get('tests_status')
    tests = {'passed': _gate('passed', 'tests passed'), 'failed': _gate('failed', 'tests failed'),
             'timeout': _gate('failed', 'tests timed out'), 'no_tests': _gate('n/a', 'no tests')
             }.get(tests_status, _gate('n/a', 'not run'))
    leak = data.get('leak_check') if isinstance(data.get('leak_check'), dict) else {}
    if data.get('blocked_by_leak_check') or (leak.get('status') and leak.get('status') != 'clean'):
        leak_gate = _gate('blocked', f'leak check: {leak.get("status") or "blocked"}')
    elif leak.get('status') == 'clean':
        leak_gate = _gate('passed', 'leak check clean')
    else:
        leak_gate = _gate('n/a', 'not run')
    review = data.get('review') if isinstance(data.get('review'), dict) else {}
    reviewer = review.get('reviewer') or 'reviewer'
    if data.get('review_required') is not True:
        review_gate = _gate('n/a', 'not required')
    elif review.get('verdict') == 'approve':
        review_gate = _gate('passed', f'approved by {reviewer}')
    elif review.get('verdict') == 'reject':
        review_gate = _gate('failed', f'rejected by {reviewer}')
    elif review.get('status') == 'error':
        review_gate = _gate('failed', f'review error: {review.get("reason") or "unknown"}')
    else:
        review_gate = _gate('waiting', review.get('next') or f'waiting for {reviewer}')
    commit = data.get('commit')
    if not commit or not (data.get('ok') or data.get('status') == 'committed'):
        approval = _gate('n/a', 'no commit')
    elif data.get('review_required') is True and review.get('verdict') != 'approve':
        approval = _gate('blocked', 'stronger-model review must approve first')
    else:
        job_id = str(data.get('job_id'))
        gate = pr_gate.load_gate(policy, job_id)
        sha = (gate.get('review') or {}).get('sha') or commit
        if (gate.get('merged') or {}).get('sha') == sha:
            approval = _gate('passed', f'merged {sha}', sha=sha)
        else:
            action = 'merge' if (gate.get('pr') or {}).get('pushed_sha') == sha else 'push'
            status = pr_gate.approval_status(policy, job_id, action, sha, now=now, records=approvals)
            if status['ok']:
                approval = _gate('passed', f'{action} approved for {sha}', sha=sha, action=action)
            else:
                # #400: the approval surface (Notch) shows the same merge brief the PR body carries.
                from . import job_dispatch
                approval = _gate('waiting', f'{action} approval needed for {sha}', sha=sha, action=action,
                                 reason=status['why'],
                                 command=f'llm-router approve {job_id} --action {action} --sha {sha}',
                                 merge_brief=job_dispatch.merge_brief(data))
    return {'tests': tests, 'leak_check': leak_gate, 'review': review_gate, 'approval': approval}


def _scan_output_logs(out_dir):
    """`{stamp: [(parsed name, path, mtime)]}` for the regular `*.log` files in `out_dir`."""
    by_stamp = {}
    if not out_dir.is_dir():
        return by_stamp
    for path in sorted(out_dir.glob('*.log')):
        parsed = parse_output_log_name(path.name)
        if not parsed:
            continue
        try:
            info = path.lstat()
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            by_stamp.setdefault(parsed['stamp'], []).append((parsed, path, info.st_mtime))
    return by_stamp


def _valid_worker(name):
    return name if isinstance(name, str) and _WORKER_RE.fullmatch(name) else None


def worker_chain(observations):
    """`{workers, worker, hops, attempt}` from `(attempt, worker or None, has_log, mtime)` observations.

    Pairs are `(attempt, worker)`, each with `has_log` (any worker log) and the newest mtime. Pairs sort by
    attempt, then logged before unlogged, then mtime, then name. Consecutive duplicates collapse, and each
    collapse boundary is a hop. The attempt is the highest over every observation, worker or not."""
    pairs = {}
    for attempt, worker, has_log, mtime in observations:
        if worker is None:
            continue
        logged, newest = pairs.get((attempt, worker), (False, mtime))
        pairs[(attempt, worker)] = (logged or has_log, max(newest, mtime))
    ordered = sorted(pairs.items(), key=lambda item: (item[0][0], not item[1][0], item[1][1], item[0][1]))
    workers, hops, prev = [], [], None
    for (attempt, worker), _ in ordered:
        if worker == prev:
            continue
        if prev is not None:
            hops.append({'from': prev, 'to': worker, 'attempt': attempt})
        workers.append(worker)
        prev = worker
    return {'workers': workers, 'worker': workers[-1] if workers else None, 'hops': hops,
            'attempt': max((observation[0] for observation in observations), default=0)}


def _worker_info(log_entries, events_files, sidecar):
    """A job's workers, hops, attempt and newest logs, from its output files (see `worker_chain`)."""
    fields, sidecar_attempt, sidecar_mtime = sidecar
    observations = []
    for meta, _path, mtime in log_entries:
        worker = None if meta['is_tests'] else _valid_worker(meta['worker'])
        if not meta['is_tests'] and worker is None:
            continue  # a log whose name fails the worker pattern is not a worker file
        observations.append((meta['attempt'], worker, True, mtime))
    for attempt, worker, _path, mtime in events_files:
        observations.append((attempt, worker, False, mtime))
    if fields:
        worker = _valid_worker((fields.get('allocation') or {}).get('worker'))
        observations.append((sidecar_attempt, worker, False, sidecar_mtime))
    info = worker_chain(observations)
    attempt = info['attempt']
    worker_logs = sorted((item for item in log_entries if not item[0]['is_tests'] and
                          _valid_worker(item[0]['worker'])), key=lambda item: item[0]['attempt'])
    tests_logs = [path for meta, path, _mtime in log_entries if meta['is_tests'] and meta['attempt'] == attempt]
    return {
        'workers': info['workers'],
        'worker': info['worker'],
        'hops': info['hops'],
        'attempt': attempt,
        'latest_log': str(worker_logs[-1][1]) if worker_logs else None,
        'latest_tests': str(tests_logs[-1]) if tests_logs else None,
    }


def _read_sidecar(out_dir, stamp):
    """`(fields, attempt, mtime)` of the newest regular `<stamp>-a<N>-allocation.json`, or `({}, 0, 0.0)`.

    Unreadable, truncated, oversized or malformed sidecars count as absent."""
    absent = ({}, 0, 0.0)
    if not stamp or not Path(out_dir).is_dir():
        return absent
    pattern = re.compile(r'^' + re.escape(stamp) + r'-a(\d+)-allocation\.json$')
    best = None
    for path in Path(out_dir).glob(f'{stamp}-a*-allocation.json'):
        match = pattern.match(path.name)
        if not match:
            continue
        try:
            info = path.lstat()
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode) and (best is None or int(match.group(1)) > best[0]):
            best = (int(match.group(1)), path, info.st_mtime)
    if best is None:
        return absent
    attempt, path, mtime = best
    got = read_bounded(path, SIDECAR_BYTES)
    if got is None or got[1]:
        return absent
    try:
        fields = allocation_dispatch.allocation_fields(json.loads(got[0].decode('utf-8', 'replace')))
    except (ValueError, TypeError, RecursionError):  # deeply nested junk must not stop the feed
        return absent
    return (fields, attempt, mtime) if fields else absent


_NO_DIR = Path(os.devnull) / 'no-output-dir'  # never a directory: stands in for an unsafe output dir


def authoritative_live_job_ids(policy):
    """Jobs with a live router/worker process in their worktree, independent of lanes.

    A directory, recent log, saved status or stale PID alone is not liveness.
    Inspect the process tree and cwd without starting workers or taking locks.
    Unavailable process information returns None. Returned IDs are private input
    to the dashboard collector, never public process metadata.
    """
    try:
        processes = subprocess.run(['ps', '-axo', 'pid=,ppid=,args='],
                                   capture_output=True, text=True, timeout=10)
        if processes.returncode:
            return None
        parents, roots = {}, set()
        for line in processes.stdout.splitlines():
            fields = line.split(None, 2)
            if len(fields) != 3:
                continue
            try:
                pid, parent = int(fields[0]), int(fields[1])
                argv = shlex.split(fields[2])
            except ValueError:
                continue
            if not argv:
                continue
            parents[pid] = parent
            # node/python launchers put the CLI script in the second argument.
            programs = {Path(arg).name for arg in argv[:2]}
            router = bool(programs & {'llm-router', 'dlr'}) or (
                '-m' in argv[:2] and len(argv) > 2 and argv[2] == 'llm_router')
            worker = bool(programs & {'codex', 'codex.js', 'claude',
                                     'cursor-agent', 'agent', 'grok-build', 'grok-bot'})
            dispatch = router and ('run-job' in argv or 'bot-dispatch' in argv or 'batch' in argv)
            if dispatch or worker:
                roots.add(pid)
        pids = set(roots)
        while True:
            children = {pid for pid, parent in parents.items() if parent in pids}
            if children <= pids:
                break
            pids.update(children)
        if not pids:
            return set()
        cwd = subprocess.run(['lsof', '-a', '-p', ','.join(map(str, sorted(pids))),
                              '-d', 'cwd', '-Fn'], capture_output=True, text=True, timeout=10)
        # lsof may return 1 for a PID that exited while still reporting other
        # live processes. Only cwd records actually returned are evidence.
        if not cwd.stdout:
            return None
    except (OSError, subprocess.TimeoutExpired):
        return None
    root = config.policy_path(policy, 'run_job', 'worktree_root', 'worktrees').resolve()
    live = set()
    for line in cwd.stdout.splitlines():
        if not line.startswith('n'):
            continue
        try:
            relative = Path(line[1:]).resolve().relative_to(root)
        except (OSError, ValueError):
            continue
        if relative.parts and _ID_RE.fullmatch(relative.parts[0]):
            live.add(relative.parts[0])
    return live


def build_live_jobs_feed(policy=None, now=None, *, authoritative_only=False):
    """Build the live jobs feed dict (`running`, `recent`, `history`, `jobs`) from router state."""
    policy = policy or config.load_policy()
    zone = config.tz(policy)
    now_dt = _parse_ts(now) or datetime.now(zone)
    jobs_dir = config.policy_path(policy, 'run_job', 'jobs_dir', 'logs/jobs')
    out_dir = config.policy_path(policy, 'run_task', 'output_dir', 'logs/task-output')
    wt_root = config.policy_path(policy, 'run_job', 'worktree_root', 'worktrees')
    live_ids = authoritative_live_job_ids(policy) if authoritative_only else None
    liveness_available = live_ids is not None
    if authoritative_only and not liveness_available:
        live_ids = set()
    terms = td.private_terms(policy)
    configured_out_dir = out_dir  # the overlap check below must see the real path, not the stand-in
    if not dir_is_safe(out_dir):  # a symlinked output directory or parent: read nothing through it
        out_dir = _NO_DIR
    logs_by_stamp = _scan_output_logs(out_dir)
    from . import pr_gate
    approvals = pr_gate.approval_records(policy)  # read once per build, not once per job

    saved = []
    if jobs_dir.is_dir():
        for path in sorted(jobs_dir.glob('*.json')):
            got = read_bounded(path, JOB_BYTES)
            if got is None or got[1]:
                continue
            try:
                data = json.loads(got[0].decode('utf-8', 'replace'))
            except (ValueError, RecursionError):
                continue
            if isinstance(data, dict):
                saved.append((str(data.get('job_id') or path.stem), data, path))
    seen_ids = {jid for jid, _, _ in saved}
    worktrees = []
    if wt_root.is_dir():
        for wt in sorted(wt_root.glob('*')):
            if (wt.is_dir() and wt.name not in seen_ids and _ID_RE.match(wt.name)
                    and (live_ids is None or wt.name in live_ids)):
                worktrees.append(wt)
    # Claim files are not read. Ownership is the router record, else a saved output_stamp.
    # Nested dirs would let whoever writes the output dir or the worktree rewrite the record.
    owned = {} if _stamp_records_untrusted(jobs_dir, configured_out_dir, wt_root) else read_stamp_records(jobs_dir)
    for jid, data, _path in saved:
        recorded = data.get('output_stamp')
        if isinstance(recorded, str) and _STAMP_RE.fullmatch(recorded):
            owned[jid] = recorded
    peers = [jid for jid, _, _ in saved] + [wt.name for wt in worktrees]

    all_jobs = []

    for jid, data, path in saved:
        match = _ID_RE.match(jid)
        stamp = _job_stamp(jid, owned, recorded=data.get('output_stamp'), peers=peers)
        sidecar = _read_sidecar(out_dir, stamp)
        info = _worker_info(logs_by_stamp.get(stamp, ()), _events_files(out_dir, stamp), sidecar)
        workers = list(data.get('workers') or info['workers'])
        worker = workers[-1] if workers else info['worker']
        started_dt = _parse_ts(data.get('started_at')) or (_stamp_to_dt(match.group('stamp'), zone) if match
                                                           else None)
        finished_dt = _parse_ts(data.get('finished_at'))
        elapsed = round((finished_dt - started_dt).total_seconds(), 1) if (started_dt and finished_dt) else None
        ok = bool(data.get('ok'))
        status = data.get('status') or ('committed' if ok else 'failed')
        state = 'done' if (ok or status == 'committed') else 'failed'
        if live_ids is not None and jid in live_ids and not finished_dt and status in (
                'running', 'testing', 'committing', 'active'):
            state = 'running' if status == 'active' else status
        log_path = info['latest_log'] or str(path)
        hops = data.get('hops') or info['hops']
        allocation = allocation_dispatch.allocation_fields(data) or sidecar[0]
        all_jobs.append({
            **allocation,
            'job_id': jid,
            'repo': Path(str(data.get('repo') or (match.group('repo') if match else jid))).name,
            'task': data.get('task') or jid,
            'worker': worker,
            'workers': workers,
            'hops': hops,
            'attempt': max(len(data.get('attempts') or ()), info['attempt'], 1),
            'started_at': started_dt.isoformat(timespec='seconds') if started_dt else None,
            'finished_at': finished_dt.isoformat(timespec='seconds') if finished_dt else None,
            'elapsed_seconds': elapsed,
            'state': state,
            'status': status,
            'ok': ok,
            'branch': data.get('branch'),
            'commit': (data.get('commit') or '')[:7] or None,
            'log_path': log_path,
            'preview': tail_preview(info['latest_log'], private_terms=terms),
            'now': None,
            'gates': finished_gates({**data, 'job_id': jid}, policy, approvals, now=now_dt),
            '_stamp': stamp,
            '_sort_ts': (finished_dt or started_dt or datetime.min.replace(tzinfo=timezone.utc)).timestamp(),
        })

    for wt in worktrees:
        match = _ID_RE.match(wt.name)
        repo_name, stamp = match.group('repo'), _job_stamp(wt.name, owned, peers=peers)
        sidecar = _read_sidecar(out_dir, stamp)
        info = _worker_info(logs_by_stamp.get(stamp, ()), _events_files(out_dir, stamp), sidecar)
        started_dt = _stamp_to_dt(match.group('stamp'), zone)
        state = 'running'
        if info['latest_tests']:
            try:
                tests_mtime = datetime.fromtimestamp(Path(info['latest_tests']).stat().st_mtime, tz=zone)
                state = 'committing' if (now_dt - tests_mtime).total_seconds() > TESTS_SETTLED_SECONDS else 'testing'
            except OSError:
                state = 'testing'
        elapsed = round(max(0.0, (now_dt - started_dt).total_seconds()), 1) if started_dt else None
        all_jobs.append({
            **sidecar[0],
            'job_id': wt.name,
            'repo': repo_name,
            'task': wt.name,
            'worker': info['worker'],
            'workers': info['workers'],
            'hops': info['hops'],
            'attempt': max(1, info['attempt']),
            'started_at': started_dt.isoformat(timespec='seconds') if started_dt else None,
            'finished_at': None,
            'elapsed_seconds': elapsed,
            'state': state,
            'status': state,
            'ok': None,
            'branch': None,
            'commit': None,
            'log_path': info['latest_log'],
            'preview': (live_preview(out_dir, stamp, private_terms=terms) or
                        tail_preview(info['latest_log'], private_terms=terms)),
            'gates': running_gates(state),
            '_stamp': stamp,
            '_sort_ts': (started_dt or now_dt).timestamp(),
        })

    running = [j for j in all_jobs if j['state'] in ('running', 'testing', 'committing')]
    finished = [j for j in all_jobs if j['state'] in ('done', 'failed')]
    running.sort(key=lambda j: -j['_sort_ts'])
    finished.sort(key=lambda j: -j['_sort_ts'])

    now_ts = now_dt.timestamp()
    recent = [j for j in finished if (now_ts - j['_sort_ts']) <= RECENT_WINDOW_SECONDS]
    history = [j for j in finished if (now_ts - j['_sort_ts']) > RECENT_WINDOW_SECONDS]

    for item in running + recent:  # history stays small: no timeline
        item['events'] = job_events(out_dir, item['_stamp'], terms)
    for item in running:
        item['now'] = now_line(item['events'], item['state'])
        if authoritative_only:
            item['liveness_verified'] = True
    for item in all_jobs:
        item.pop('_sort_ts', None)
        item.pop('_stamp', None)

    return clean_obj({
        **({'liveness_available': liveness_available} if authoritative_only else {}),
        'updated_at': now_dt.isoformat(timespec='seconds'),
        'running': running,
        'recent': recent,
        'history': history,
    }, terms)
