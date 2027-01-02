"""Shared Agent Skills and baseline Claude Code plugins per task class (#96).

Because plugins and skills consume prompt context tokens, DLR enables them per task class rather
than globally:
  - `feature`:    `['superpowers-tdd', 'context7', 'code-simplifier']`
  - `bugfix`:     `['superpowers-tdd', 'code-review']`
  - `review`:     `['code-review']`
  - `mechanical`: `['code-simplifier']`
  - `draft`:      `[]` (zero plugin context overhead for short drafts)

Shared skills live in one packaged folder (`src/llm_router/examples/skills/`) and can be loaded
by any worker (`claude`, `codex`, `cursor`, `grok-build`).

Optional Skill++ routing metadata (`when_not_to_use`, `differs_from`) disambiguates overlapping
skills for deterministic routing evals (#511).
"""
import json
import re
from pathlib import Path

from . import config, security

BASELINE_PLUGINS = (
    'superpowers-tdd',
    'code-review',
    'context7',
    'code-simplifier',
    'playwright',
)

DEFAULT_CLASS_PLUGINS = {
    'feature': ['superpowers-tdd', 'context7', 'code-simplifier'],
    'bugfix': ['superpowers-tdd', 'code-review'],
    'review': ['code-review'],
    'mechanical': ['code-simplifier'],
    'draft': [],
}

ROUTING_METADATA_KEYS = ('when_not_to_use', 'differs_from')


class SkillRoutingMetadataError(ValueError):
    """Invalid optional routing metadata on a skill, worker, or role description."""


def skills_dir(custom_dir=None):
    if custom_dir is not None:
        return Path(custom_dir).expanduser().resolve()
    return Path(__file__).resolve().parent / 'examples' / 'skills'


def plugins_for_class(policy, task_class):
    """Return the list of enabled skills/plugins for `task_class` (per-class, never global)."""
    if task_class is None:
        return []
    if task_class not in config.TASK_CLASSES and task_class != 'design':
        raise config.ConfigError(f'unknown task class {task_class!r}')
    configured = ((policy or {}).get('class_plugins') or {}).get(task_class)
    if isinstance(configured, list):
        return [str(p) for p in configured if str(p) in BASELINE_PLUGINS]
    if task_class == 'design':
        return ['playwright', 'code-review']
    return list(DEFAULT_CLASS_PLUGINS.get(task_class, ()))


def _parse_frontmatter_scalar(raw):
    value = raw.strip()
    if value in ('true', 'false'):
        return (value == 'true')
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return value.strip('"\'')


def parse_skill_document(text):
    """Parse YAML-style frontmatter and markdown body from a skill file."""
    if not (text or '').startswith('---\n'):
        return {}, text or ''
    parts = text.split('\n---\n', 1)
    if len(parts) != 2:
        return {}, text
    header, body = parts[0][4:], parts[1]
    meta = {}
    for line in header.splitlines():
        if ':' not in line:
            continue
        key, raw = line.split(':', 1)
        meta[key.strip()] = _parse_frontmatter_scalar(raw)
    return meta, body


def _coerce_phrase_list(value, field_name):
    if value is None:
        return []
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, list):
        phrases = []
        for item in value:
            if not isinstance(item, str):
                raise SkillRoutingMetadataError(
                    f'{field_name} entries must be strings, got {type(item).__name__}'
                )
            phrase = item.strip()
            if phrase:
                phrases.append(phrase)
        return phrases
    raise SkillRoutingMetadataError(
        f'{field_name} must be a string or list of strings, got {type(value).__name__}'
    )


def normalize_routing_metadata(meta):
    """Validate and normalize optional routing fields on skill/worker/role metadata."""
    if not isinstance(meta, dict):
        raise SkillRoutingMetadataError('routing metadata must be a mapping')
    out = dict(meta)
    if 'when_not_to_use' in out:
        out['when_not_to_use'] = _coerce_phrase_list(out['when_not_to_use'], 'when_not_to_use')
    if 'differs_from' in out:
        out['differs_from'] = _coerce_phrase_list(out['differs_from'], 'differs_from')
    return out


def load_skill_metadata(name, directory=None):
    """Load parsed frontmatter for a skill, including optional routing metadata."""
    path = skills_dir(directory) / f'{name}.md'
    if not path.is_file():
        return {}
    meta, _body = parse_skill_document(path.read_text(errors='replace'))
    if not meta:
        return {}
    return normalize_routing_metadata(meta)


def render_routing_metadata_block(meta):
    """Render Skill++ boundary lines for worker/role/skill routing text."""
    lines = []
    when_not = meta.get('when_not_to_use') or []
    if when_not:
        lines.append('**When not to use:** ' + '; '.join(when_not))
    differs = meta.get('differs_from') or []
    if differs:
        lines.append('**Differs from:** ' + '; '.join(differs))
    return '\n'.join(lines)


def format_skill_prompt_block(name, directory=None):
    """Render a skill for worker prompts: description, routing boundaries, then body."""
    path = skills_dir(directory) / f'{name}.md'
    if not path.is_file():
        return ''
    raw = security.redact(path.read_text(errors='replace').strip())
    meta, body = parse_skill_document(raw)
    if not meta:
        return raw
    try:
        meta = normalize_routing_metadata(meta)
    except SkillRoutingMetadataError:
        raise
    title = meta.get('name') or name
    chunks = [f'### Skill: `{title}`']
    if meta.get('description'):
        chunks.append(meta['description'])
    boundary = render_routing_metadata_block(meta)
    if boundary:
        chunks.append(boundary)
    body_text = body.strip()
    if body_text:
        chunks.append(body_text)
    return '\n'.join(chunks)


def load_skill_text(name, directory=None):
    path = skills_dir(directory) / f'{name}.md'
    if not path.is_file():
        return ''
    return security.redact(path.read_text(errors='replace').strip())


def render_worker_rules():
    """Render the mandatory packaged rules for every run-job worker, independent of task class."""
    text = load_skill_text('dlr-worker-rules')
    if not text:
        raise ValueError('packaged DLR worker rules are missing or empty')
    return ('## Shared DLR Worker Rules\n\n'
            'Source: `examples/skills/dlr-worker-rules.md` (packaged with llm_router).\n\n' + text)


def render_class_skills(policy, task_class, directory=None):
    """Render only the skills assigned to `task_class` so unrelated plugins never bloat tokens."""
    names = plugins_for_class(policy, task_class)
    if not names:
        return ''
    blocks = []
    for name in names:
        text = format_skill_prompt_block(name, directory=directory)
        if text:
            blocks.append(text)
        else:
            blocks.append(f'### Plugin: `{name}` (enabled for `{task_class}`)')
    return '## Active Task-Class Skills\n\n' + '\n\n'.join(blocks)


def _description_overlap_score(description, task_lower):
    words = {w for w in re.findall(r'[a-z]{4,}', (description or '').lower())}
    if not words:
        return 0
    return sum(1 for w in words if w in task_lower)


_STOPWORDS = frozenset(
    {'prefer', 'when', 'task', 'names', 'this', 'that', 'from', 'with', 'only', 'does', 'not'}
)


def _hint_matches_task(hint, task_lower):
    hint_words = [
        w for w in re.findall(r'[a-z]{4,}', hint.lower())
        if w not in _STOPWORDS
    ]
    if not hint_words:
        return False
    matches = sum(1 for w in hint_words if w in task_lower)
    return matches >= min(2, len(hint_words))


def _peer_routing_adjustments(loaded, task_lower):
    """When a skill's differs_from names a peer and the hint matches, prefer the peer."""
    adjustments = {name: 0 for name, _ in loaded}
    known = set(adjustments)
    for name, meta in loaded:
        for entry in meta.get('differs_from') or []:
            if ':' not in entry:
                continue
            peer, hint = entry.split(':', 1)
            peer = peer.strip()
            if peer not in known:
                continue
            if _hint_matches_task(hint, task_lower):
                adjustments[peer] += 10
                adjustments[name] -= 4
    return adjustments


def _exclusion_matches(when_not_to_use, task_lower):
    matched = [phrase for phrase in when_not_to_use if phrase.lower() in task_lower]
    if not matched:
        return None
    return '; '.join(matched)


def route_skill_candidates(skill_names, task_text, directory=None):
    """Deterministically pick one skill among overlapping candidates (#511)."""
    task_lower = (task_text or '').lower()
    loaded = []
    for name in skill_names:
        meta = load_skill_metadata(name, directory=directory)
        if not meta:
            meta = {'name': name, 'description': ''}
        loaded.append((name, meta))

    excluded = []
    exclusion_reasons = {}
    eligible = []
    for name, meta in loaded:
        reason = _exclusion_matches(meta.get('when_not_to_use') or [], task_lower)
        if reason:
            excluded.append(name)
            exclusion_reasons[name] = reason
        else:
            eligible.append((name, meta))

    if not eligible:
        eligible = [(name, meta) for name, meta in loaded if name not in excluded]
    if len(eligible) == 1:
        return {'selected': eligible[0][0], 'excluded': excluded, 'exclusion_reasons': exclusion_reasons}

    adjustments = _peer_routing_adjustments(loaded, task_lower)

    def score(item):
        name, meta = item
        total = _description_overlap_score(meta.get('description'), task_lower)
        total += adjustments.get(name, 0)
        return (total, name)

    best_name = max(eligible, key=score)[0]
    return {'selected': best_name, 'excluded': excluded, 'exclusion_reasons': exclusion_reasons}


def compare_per_class_vs_global_tokens(task_class, policy=None, directory=None):
    """Compare prompt token overhead of loading skills per task class vs loading all plugins globally."""
    global_text = '\n\n'.join(
        load_skill_text(name, directory=directory) or f'Plugin: {name}'
        for name in BASELINE_PLUGINS
    )
    scoped_text = render_class_skills(policy, task_class, directory=directory)
    global_tokens = max(1, (len(global_text) + 3) // 4)
    scoped_tokens = (len(scoped_text) + 3) // 4
    return {
        'task_class': task_class,
        'global_tokens': global_tokens,
        'scoped_tokens': scoped_tokens,
        'tokens_saved': global_tokens - scoped_tokens,
        'equal_or_lower_tokens': scoped_tokens <= global_tokens,
    }