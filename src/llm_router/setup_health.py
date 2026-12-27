"""Effective setup routing and opt-in migration (#546).

Callers supply their already loaded effective policy; this module never discovers
personal settings. The module command reads only an explicitly named setup profile.
"""
import argparse
from copy import deepcopy
import json
import os
import shlex
import stat

from . import config, roles, setup_profile


def role_pin(policy, role):
    overrides = ((policy.get('setup') or {}).get('worker_overrides') or {})
    return deepcopy((overrides.get('roles') or {}).get(role) or overrides.get('default'))


def configured_worker_reason(policy, worker):
    """Configuration gates only: no meter reads or worker launches."""
    setup = policy.get('setup')
    if setup is not None and worker not in setup_profile.validate_setup(setup)['enabled_workers']:
        return 'setup_disabled'
    if worker in (policy.get('never') or []):
        return 'never'
    if config.grok_build_not_allowed(policy, worker):
        return 'grok_build_not_allowed'
    if config.blocked_worker(policy, worker):
        return 'blocked_by_policy'
    if (worker not in policy.get('unmetered_workers', [])
            and (policy.get('quota', {}).get(worker) or {}).get('enabled') is False):
        return 'meter_disabled'
    return None


def selection_diagnostics(policy, role, result, *, exclude=(), author_worker=None, gate_reasons=None):
    """Immediate, serializable explanation for role/job callers, including an empty pool."""
    saved = deepcopy((policy.get('role_order') or {}).get(role))
    pin = role_pin(policy, role)
    diagnostics = {'saved_order': saved, 'saved_pin': pin,
                   'excluded_workers': sorted(exclude), 'author_worker': author_worker,
                   'never': list(policy.get('never') or []),
                   'setup_enabled_workers': deepcopy((policy.get('setup') or {}).get('enabled_workers')),
                   'gate_reasons': dict(gate_reasons or {})}
    status = 'blocked' if result['worker'] is None else 'ready'
    explanation = (f'{role}: no eligible worker' if status == 'blocked'
                   else f'{role}: selected {result["worker"]}')
    explanation += (f'; saved order={saved!r}; saved pin={pin!r}; '
                    f'excluded={diagnostics["excluded_workers"]!r}; author={author_worker!r}; '
                    f'never={diagnostics["never"]!r}; setup enabled={diagnostics["setup_enabled_workers"]!r}; '
                    f'gates={diagnostics["gate_reasons"]!r}')
    return {'status': status, 'diagnostics': diagnostics, 'explain': explanation}


def routing_health(policy, *, saved_profile=None, eligible=(), meters=None, exclude=(), author_worker=None):
    """Report effective routing for refresh/health callers without reading any state.

    ``eligible`` and ``meters`` are caller-supplied observations. An omitted eligible
    list is empty, not proof that configured workers are currently available.
    ``effective_order`` describes configured capability; ``eligible_workers`` also
    applies observations and per-job exclusions. No configuration is changed.
    """
    saved = policy if saved_profile is None else saved_profile
    default_policy = deepcopy(policy)
    default_policy['role_order'] = {}
    default_policy['class_order'] = {}
    report = {'roles': {}, 'classes': {}, 'warnings': [],
              'eligible': list(eligible), 'excluded_workers': sorted(set(exclude)),
              'author_worker': author_worker}
    for role in roles.ROLES:
        order = roles.role_order(policy, role)
        default = roles.role_order(default_policy, role)
        saved_orders = saved.get('role_order') or {}
        saved_order = deepcopy(saved_orders.get(role))
        if role in saved_orders:
            origin = 'unknown' if (saved.get('setup') or {}).get('version') == 1 else 'explicit'
        else:
            origin = 'user_config' if role in (policy.get('role_order') or {}) else 'default'
        pin = role_pin(policy, role)
        effective = [worker for worker in order if not configured_worker_reason(policy, worker)]
        if pin:
            effective = [worker for worker in effective if worker == pin['worker']]
        selection = roles.select_for_role(role, policy, eligible=report['eligible'], meters=meters,
                                          exclude=report['excluded_workers'], author_worker=author_worker)
        differs = saved_order is not None and saved_order != default
        report['roles'][role] = {'origin': origin, 'saved_order': saved_order, 'pin': pin,
                                 'default_order': default, 'configured_order': order,
                                 'effective_order': effective, 'enabled': bool(effective),
                                 'differs_from_defaults': differs,
                                 'eligible_workers': selection['candidates'], 'selection': selection}
        if origin == 'unknown':
            report['warnings'].append(f'{role}: saved order has unknown origin; preserve until explicitly migrated')
        if differs:
            report['warnings'].append(f'{role}: saved order differs from current defaults')
    for name in config.TASK_CLASSES:
        saved_order = deepcopy((saved.get('class_order') or {}).get(name))
        default = config.worker_order(default_policy, name)
        report['classes'][name] = {'saved_order': saved_order, 'default_order': default,
                                   'effective_order': config.worker_order(policy, name),
                                   'differs_from_defaults': saved_order is not None and saved_order != default}
    return report


def _read_profile(path):
    destination = setup_profile._destination(path)
    descriptor = os.open(destination, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor, 'r') as handle:
        status = os.fstat(handle.fileno())
        if not stat.S_ISREG(status.st_mode) or status.st_nlink != 1:
            raise config.ConfigError('setup source must be an unlinked regular profile file')
        try:
            fragment = json.load(handle)
        except (ValueError, UnicodeError):
            raise config.ConfigError('setup profile is not valid JSON') from None
    return destination, setup_profile.validate_profile(fragment)


def migrate_profile(path, *, inherit_roles=(), inherit_classes=(), apply=False, now=None):
    """Remove only selected saved lists. Dry-run by default; writes require approval.

    Retained legacy lists stay version 1/unknown. Equality with today's defaults
    is never used to guess a user's intent. All pins and other settings survive.
    """
    setup_profile._names(list(inherit_roles), roles.ROLES, 'inherit_roles')
    setup_profile._names(list(inherit_classes), config.TASK_CLASSES, 'inherit_classes')
    if not inherit_roles and not inherit_classes:
        raise config.ConfigError('select at least one saved role or class list to inherit')
    if type(apply) is not bool:
        raise config.ConfigError('apply must be an explicit boolean approval')
    destination, original = _read_profile(path)
    proposed = deepcopy(original)
    removed = {'role_order': {}, 'class_order': {}}
    for section, names in (('role_order', inherit_roles), ('class_order', inherit_classes)):
        for name in names:
            if name in proposed[section]:
                removed[section][name] = proposed[section].pop(name)
    setup_profile.validate_profile(proposed)
    config.validate(config.deep_merge(config.defaults(), proposed))
    changed = proposed != original
    written = setup_profile.write_profile(proposed, destination, now=now) if apply and changed else None
    return {'path': str(destination), 'applied': written is not None, 'changed': changed,
            'backup': written['backup'] if written else None, 'removed_orders': removed,
            'proposed_profile': proposed}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest='command', required=True)
    health = subcommands.add_parser('health', help='report an explicitly supplied setup profile')
    health.add_argument('--profile', required=True)
    health.add_argument('--eligible', action='append', default=[], choices=setup_profile.WORKERS)
    health.add_argument('--exclude', action='append', default=[], choices=setup_profile.WORKERS)
    health.add_argument('--author-worker', choices=setup_profile.WORKERS)
    migration = subcommands.add_parser('migrate', help='preview selected lists inheriting defaults')
    migration.add_argument('--profile', required=True)
    migration.add_argument('--inherit-role', action='append', default=[], choices=roles.ROLES)
    migration.add_argument('--inherit-class', action='append', default=[], choices=config.TASK_CLASSES)
    migration.add_argument('--apply', action='store_true', help='approve replacement after a private backup')
    args = parser.parse_args(argv)
    try:
        if args.command == 'migrate':
            result = migrate_profile(args.profile, inherit_roles=args.inherit_role,
                                     inherit_classes=args.inherit_class, apply=args.apply)
        else:
            destination, fragment = _read_profile(args.profile)
            policy = config.validate(config.deep_merge(config.defaults(), fragment))
            result = routing_health(policy, saved_profile=fragment, eligible=args.eligible,
                                    exclude=args.exclude, author_worker=args.author_worker)
            result['scope'] = 'explicit profile plus packaged defaults; pass the merged policy to routing_health for runner health'
            prefix = f'python -m llm_router.setup_health migrate --profile {shlex.quote(str(destination))}'
            result['migration_previews'] = ([f'{prefix} --inherit-role {role}'
                                              for role in fragment['role_order']]
                                             + [f'{prefix} --inherit-class {name}'
                                                for name in fragment['class_order']])
        print(json.dumps(result, indent=2))
        return 0
    except (config.ConfigError, OSError) as error:
        # Never echo file contents or arbitrary invalid values.
        print(json.dumps({'error': 'setup profile operation failed', 'reason':
                          str(error) if isinstance(error, config.ConfigError) else 'profile filesystem operation failed'}))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
