"""Read the original phase profile and edit scanner, report and disclosure settings."""
import fcntl
import json

import model_config
import schedule_config
import scan_config
from repo_config import parse
from target_visibility import atomic_text


DEFAULT_PHASES = '1 2 3 4'
PHASES = ('1', '2', '3', '4', '5', '6')
SUBMISSION = {'submit_advisories': False, 'advisory_dry_run': True, 'advisory_mode': 'report',
              'max_advisories_per_cycle': 1, 'advisory_min_severity': 'medium',
              'advisory_min_confidence': 'high'}
RUN = ('enabled', 'interval_minutes', 'jobs')
GLOBAL = (*RUN, *SUBMISSION, 'report_enabled', 'report_model', 'phase_enabled', 'phase_model')
TARGET = ('submit_advisories', 'report_enabled', 'report_model', 'inherit_reporting', 'phase_enabled', 'phase_model')


def document(path):
    try:
        value = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise ValueError('Expected a settings object')
    return value


def selection(value):
    """Return a canonical ascending selection, the same way the scanner reads it."""
    return schedule_config.phases(value, True).split()


def models(values):
    if not isinstance(values, dict):
        raise ValueError('Invalid phase models')
    result = {}
    for stage, value in values.items():
        if stage not in PHASES or not isinstance(value, (str, list)):
            continue
        chain = model_config.normalize_chain(value)
        if chain:
            result[stage] = chain
    return result


def profile(config):
    schedule = document(config / 'schedule.json')
    overrides = document(config / 'scan-overrides.json')
    targets = overrides.get('targets', {})
    if not isinstance(targets, dict):
        raise ValueError('Invalid target profiles')
    options = {}
    for field, default in SUBMISSION.items():
        value = schedule.get(field, default)
        if isinstance(default, bool) and isinstance(value, str):
            value = {'true': True, 'yes': True, '1': True, 'on': True, 'false': False, 'no': False, '0': False, 'off': False}.get(value.strip().lower(), default)
        if field == 'max_advisories_per_cycle' and isinstance(value, str) and value.isdecimal():
            value = int(value)
        options[field] = validate(field, value)
    result = {}
    for repo, item in targets.items():
        if not isinstance(item, dict):
            raise ValueError('Invalid target profile')
        result[repo] = {'phases': selection(item['phases']) if item.get('phases') is not None else None,
                        'models': models(item.get('phase_models', {})), 'excluded': item.get('exclude_from_auto_submit') is True}
    saved = schedule_config.normalize(schedule)
    base = model_config.describe(config / 'model.txt')
    return {'phases': selection(schedule.get('phases', DEFAULT_PHASES)), 'submission': options,
            'models': models(overrides.get('global_phase_models', {})), 'targets': result,
            'run': {field: saved[field] for field in RUN},
            # The scanner default: the saved chain, or the built-in one.
            'base': base['model'], 'base_models': base['models'],
            'base_saved': base['model'] if base['configured'] else '',
            'base_saved_models': base['models'] if base['configured'] else [],
            'base_default': base['default']}


def validate(field, value):
    if field == 'enabled' and type(value) is bool:
        return value
    if field == 'interval_minutes' and type(value) is int and 5 <= value <= 10080:
        return value
    if field == 'jobs' and type(value) is int and 1 <= value <= 8:
        return value
    if field in ('report_enabled', 'submit_advisories', 'advisory_dry_run') and type(value) is bool:
        return value
    if field == 'advisory_mode' and value in ('report', 'advisory'):
        return value
    if field == 'max_advisories_per_cycle' and type(value) is int and 1 <= value <= 10:
        return value
    if field == 'advisory_min_severity' and value in schedule_config.VALID_SEVERITIES:
        return value
    if field == 'advisory_min_confidence' and value in schedule_config.VALID_CONFIDENCES:
        return value
    raise ValueError('Invalid reporting setting')


def phase_setting(field, value):
    """Return (phase, 'enabled' or 'model', value) for a phase field, or None for any other field."""
    if field in ('report_enabled', 'report_model'):
        phase, kind = '6', field.removeprefix('report_')
    elif field in ('phase_enabled', 'phase_model'):
        kind = field.removeprefix('phase_')
        if not isinstance(value, dict):
            raise ValueError('Invalid phase setting')
        if kind == 'enabled':
            if set(value) != {'phase', 'enabled'}:
                raise ValueError('Invalid phase setting')
            phase, value = value['phase'], value['enabled']
        else:
            if 'phase' not in value or not ({'model', 'models'} & set(value)):
                raise ValueError('Invalid phase setting')
            phase = value['phase']
            value = value['models'] if 'models' in value else value['model']
    else:
        return None
    if not isinstance(phase, str) or phase not in PHASES:
        raise ValueError('Invalid phase setting')
    if kind == 'model':
        return phase, kind, model_config.normalize_chain(value)
    if type(value) is not bool:
        raise ValueError('Invalid phase setting')
    return phase, kind, value


def check(data, path, schedule_path):
    """Refuse a document that the runner would reject or read differently."""
    try:
        if path == schedule_path:
            schedule_config.normalize(data, strict=True)
        else:
            scan_config.normalize(data)
    except ValueError as exc:
        raise ValueError('Invalid saved profile') from exc


def set_setting(config, repo, field, value):
    target = repo is not None
    if target and (not isinstance(repo, str) or repo not in parse((config / 'repos.txt').read_text())
                   or field not in TARGET):
        raise ValueError('Invalid target setting')
    if not target and field not in GLOBAL:
        raise ValueError('Invalid setting')
    inherit = target and field == 'inherit_reporting' and value is True
    phase = None if inherit else phase_setting(field, value)
    if phase is not None and phase[1] == 'model':
        phase = (phase[0], phase[1], model_config.check_chain_allowed(
            phase[2], config_path=config / 'model.txt'))
    if phase is None and not inherit:
        value = validate(field, value)
    schedule_path = config / 'schedule.json'
    path = config / 'scan-overrides.json' if target or (phase and phase[1] == 'model') else schedule_path
    config.mkdir(parents=True, exist_ok=True)
    with path.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = document(path)
        section = data
        if target:
            targets = data.setdefault('targets', {})
            if not isinstance(targets, dict):
                raise ValueError('Invalid saved targets')
            section = targets.setdefault(repo, {})
        if not isinstance(section, dict):
            raise ValueError('Invalid saved profile')
        if phase and phase[1] == 'model':
            stage, _, chain = phase
            values = section.setdefault('phase_models' if target else 'global_phase_models', {})
            if not isinstance(values, dict):
                raise ValueError('Invalid saved models')
            if chain:
                values[stage] = chain
            else:
                values.pop(stage, None)
        elif inherit:
            section.pop('phases', None)
        elif phase:
            stage, _, enabled = phase
            base = selection(document(schedule_path).get('phases', DEFAULT_PHASES))
            current = selection(section['phases']) if section.get('phases') is not None else base
            phases = [p for p in current if p != stage]
            if enabled:
                phases.append(stage)
            phases = selection(phases)   # Re-enabling a phase inserts it in order.
            if not phases:
                raise ValueError('At least one saved phase is required')
            if phases != current:
                section['phases'] = ' '.join(phases)
        elif target:
            section['exclude_from_auto_submit'] = not value
        else:
            if field == 'submit_advisories' and value and not section.get(field):
                section['advisory_dry_run'] = True
            section[field] = value
        check(data, path, schedule_path)
        atomic_text(path, json.dumps(data, indent=2, sort_keys=True) + '\n')
