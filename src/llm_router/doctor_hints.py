"""First-run guidance shared by doctor and sign-in preflight."""


def next_step(policy):
    """Return one actionable line when no workers have been ranked yet."""
    if policy.get('worker_order'):
        return None
    return ('No workers configured. Run llm-router init --workers codex --non-interactive '
            'to choose a worker, or follow README Quickstart (no AI account needed).')
