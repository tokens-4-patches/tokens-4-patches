"""Read the original phase profile and edit only local-report and disclosure settings."""
import fcntl
import json

import model_config
from repo_config import parse
from target_visibility import atomic_text


DEFAULT_PHASES = '1 2 3 4'
SUBMISSION = {'submit_advisories': False, 'advisory_dry_run': True, 'advisory_mode': 'report', 'max_advisories_per_cycle': 1}


def document(path):
    try:
        value = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise ValueError('Expected a settings object')
    return value


def selection(value):
    parts = [str(p).strip() for p in value] if isinstance(value, list) else str(value).replace(',', ' ').split()
    if not parts or any(p not in ('1', '2', '3', '4', '5', '6') for p in parts):
        raise ValueError('Invalid saved phase selection')
    return list(dict.fromkeys(parts))


def models(values):
    if not isinstance(values, dict):
        raise ValueError('Invalid phase models')
    return {stage: model_config.normalize(value) for stage, value in values.items()
            if stage in ('1', '2', '3', '4', '5', '6') and isinstance(value, str) and value}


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
    return {'phases': selection(schedule.get('phases', DEFAULT_PHASES)), 'submission': options,
            'models': models(overrides.get('global_phase_models', {})), 'targets': result,
            'base': model_config.describe(config / 'openrouter.model')['model']}


def validate(field, value):
    if field == 'report_model' and isinstance(value, str):
        return model_config.normalize(value)
    if field in ('report_enabled', 'submit_advisories', 'advisory_dry_run') and type(value) is bool:
        return value
    if field == 'advisory_mode' and value in ('report', 'advisory'):
        return value
    if field == 'max_advisories_per_cycle' and type(value) is int and 1 <= value <= 10:
        return value
    raise ValueError('Invalid reporting setting')


def set_setting(config, repo, field, value):
    inherit = field == 'inherit_reporting' and repo is not None and value is True
    if not inherit:
        value = validate(field, value)
    target = repo is not None
    if target and (not isinstance(repo, str) or repo not in parse((config / 'repos.txt').read_text())
                   or field not in ('report_enabled', 'submit_advisories', 'report_model', 'inherit_reporting')):
        raise ValueError('Invalid target setting')
    schedule_path = config / 'schedule.json'
    path = config / 'scan-overrides.json' if target or field == 'report_model' else schedule_path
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
        if field == 'report_model':
            values = section.setdefault('phase_models' if target else 'global_phase_models', {})
            if not isinstance(values, dict):
                raise ValueError('Invalid saved models')
            if value:
                values['6'] = value
            else:
                values.pop('6', None)
        elif field == 'report_enabled' or inherit:
            base = selection(document(schedule_path).get('phases', DEFAULT_PHASES))
            current = selection(section['phases']) if section.get('phases') is not None else base
            enabled = '6' in base if inherit else value
            phases = [p for p in current if p != '6' or enabled]
            if enabled and '6' not in phases:
                phases.append('6')
            if not phases:
                raise ValueError('At least one saved phase is required')
            if target and inherit:
                section.pop('exclude_from_auto_submit', None)
                if current == base or phases == base:
                    section.pop('phases', None)
                else:
                    section['phases'] = ' '.join(phases)
            elif phases != current:
                section['phases'] = ' '.join(phases)
        elif target:
            section['exclude_from_auto_submit'] = not value
        else:
            if field == 'submit_advisories' and value and not section.get(field):
                section['advisory_dry_run'] = True
            section[field] = value
        atomic_text(path, json.dumps(data, indent=2, sort_keys=True) + '\n')
