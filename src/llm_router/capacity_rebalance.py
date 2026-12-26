"""Capacity-aware reordering on top of meter-aware selection (#549).

Coding ranking strength may nudge coder ordering slightly; review summaries never influence
reviewer picks. When meter evidence is missing or stale for a candidate, that worker's slot is
left unchanged so legacy routing behaviour is preserved.
"""
from datetime import datetime

from . import config, worker_ranking

ORCHESTRATOR = config.ORCHESTRATOR
GROK_BUILD = 'grok-build'
CODING_SMALL_TASK_CHARS = 6000
STRENGTH_WEIGHT = 0.15


def _meter_of(snapshot, name):
    from . import selection
    return selection._meter_of(snapshot, name)


def capacity_runway(remaining_pct, seconds_to_reset):
    if remaining_pct is None or seconds_to_reset is None or seconds_to_reset <= 0:
        return None
    remaining = float(remaining_pct)
    hours = max(float(seconds_to_reset) / 3600.0, 0.25)
    return remaining / hours


def _headroom_from_snapshot(snapshot, name):
    used, reset = _meter_of(snapshot, name)
    if used is None:
        return None, None
    remaining = 100.0 - float(used)
    if reset is None:
        return remaining, None
    now = datetime.fromisoformat(snapshot['as_of'].replace('Z', '+00:00'))
    seconds = max(0, int((reset - now).total_seconds()))
    return remaining, seconds


def apply(allocation, snapshot, *, role=None, ranking=None, task_chars=0, author_worker=None):
    """Reorder unpaced metered slots toward higher capacity runway (and coding strength for coders)."""
    if role is not None and role not in ('coder', 'judge', 'advisor'):
        return allocation
    order = allocation.get('order') or []
    if len(order) < 2:
        return allocation
    paced = set((snapshot.get('pacing') or {}).get('members') or ())
    slots = []
    for index, name in enumerate(order):
        if name in (ORCHESTRATOR, GROK_BUILD):
            continue
        worker = (snapshot.get('workers') or {}).get(name) or {}
        if not worker.get('gate_eligible', True):
            continue
        remaining, seconds = _headroom_from_snapshot(snapshot, name)
        if remaining is None:
            continue
        runway = capacity_runway(remaining, seconds)
        if runway is None:
            continue
        strength = 0.0
        if role in (None, 'coder'):
            strength = worker_ranking.ranking_strength(ranking, 'coding', name) or 0.0
        bias = 0.0
        if role in ('judge', 'advisor') and author_worker and name == author_worker:
            bias -= 1.0
        if role in (None, 'coder') and name == 'codex' and task_chars <= CODING_SMALL_TASK_CHARS:
            bias += 0.05
        if name in paced:
            continue
        slots.append((index, name, runway + STRENGTH_WEIGHT * strength + bias))
    if len(slots) < 2:
        return allocation
    ranked = sorted(slots, key=lambda item: (-item[2], item[0]))
    if [item[1] for item in ranked] == [item[1] for item in slots]:
        return allocation
    new_order = list(order)
    for (index, _, _), (_, name, _) in zip(slots, ranked):
        new_order[index] = name
    allocation['order'] = new_order
    allocation['worker'] = new_order[0] if new_order else None
    moved = {name for _, name, _ in slots}
    for rank, name in enumerate(new_order, 1):
        why = allocation['reasons'][name].rsplit('; final_rank=', 1)[0]
        if name in moved:
            why += '; capacity_rebalance=runway_plus_strength'
        allocation['reasons'][name] = why + f'; final_rank={rank}'
    return allocation