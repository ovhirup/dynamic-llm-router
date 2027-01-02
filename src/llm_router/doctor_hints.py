"""First-run guidance shared by doctor and sign-in preflight."""

import shutil

from . import config, cooldown, job_dispatch, quota_service


def review_warnings(policy):
    """Diagnose automatic review from configuration and caches, without a worker probe."""
    workers = set(policy.get('worker_order') or [])
    for orders in ('class_order', 'role_order'):
        for order in (policy.get(orders) or {}).values():
            workers.update(order)
    workers = [worker for worker in workers if not config.blocked_worker(policy, worker)]
    if not any(job_dispatch.review_required(worker) for worker in workers):
        return []

    # Automatic stronger-model review currently runs only Claude. A judge role pin
    # does not change unit_review's reviewer; the chat fallback is a manual packet.
    runnable = not config.blocked_worker(policy, 'claude')
    runnable = runnable and 'claude' not in (policy.get('ineligible') or {})
    runnable = runnable and 'claude' not in cooldown.active()
    command = policy['run_task']['commands'].get('claude') or []
    executable = command[0] if command else ''
    for placeholder in config.BINARY_DEFAULTS:
        executable = executable.replace('{' + placeholder + '}', config.binary(policy, placeholder))
    runnable = runnable and bool(executable and shutil.which(executable))
    if runnable:
        rows = quota_service.status_rows(dict(policy, worker_order=['claude']))
        runnable = any(row['eligible'].startswith('yes') for row in rows)
    if runnable:
        return []
    return ['Review required but no automatic reviewer can run with the current configuration '
            'and cached meters. run-job returns with review pending. Use another configured worker '
            'on the saved packet or a human review, then record the verdict; see README '
            '"Reviewing without Claude". Doctor does not verify reviewer sign-in.']


def next_step(policy):
    """Return one actionable line when no workers have been ranked yet."""
    if policy.get('worker_order'):
        return None
    return ('No workers configured. Run llm-router init --auto after a worker CLI is installed and signed in, '
            'or llm-router init --workers codex --non-interactive, or follow README Quickstart '
            '(no AI account needed).')
