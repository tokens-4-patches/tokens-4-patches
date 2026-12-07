"""Global phase models and per-target scan overrides (config/scan-overrides.json)."""
import argparse
import json
import shlex
from pathlib import Path

import model_config
import repo_config
import schedule_config

FILENAME = 'scan-overrides.json'
VALID_PHASES = schedule_config.VALID_PHASES


def default_path(config_file):
    """The override file that sits next to a config file such as repos.txt."""
    return Path(config_file).with_name(FILENAME)


def phase_models(value):
    if not isinstance(value, dict):
        raise ValueError('phase models must be an object')
    result = {}
    for phase, models in value.items():
        if phase not in VALID_PHASES or not isinstance(models, (str, list)):
            raise ValueError('phase models must map phases 1..6 to model chains')
        chain = model_config.normalize_chain(models)
        if chain:
            result[phase] = chain
    return result


def normalize(value):
    if not isinstance(value, dict):
        raise ValueError('scan overrides must be an object')
    targets = value.get('targets', {})
    if not isinstance(targets, dict):
        raise ValueError('target overrides must be an object')
    result = {'global_phase_models': phase_models(value.get('global_phase_models', {})), 'targets': {}}
    for repo, override in targets.items():
        if not isinstance(repo, str) or repo_config.normalize(repo) != repo or not isinstance(override, dict):
            raise ValueError('invalid target override')
        phases = override.get('phases')
        if phases is not None:
            phases = schedule_config.phases(phases, True)
        models = phase_models(override.get('phase_models', {}))
        excluded = override.get('exclude_from_auto_submit', False)
        if not isinstance(excluded, bool):
            raise ValueError('exclude_from_auto_submit must be a boolean')
        if phases is not None or models or excluded:
            result['targets'][repo] = {'phases': phases, 'phase_models': models}
            if excluded:
                result['targets'][repo]['exclude_from_auto_submit'] = True
    return result


def load(path):
    try:
        raw = Path(path).read_text(encoding='utf-8')
    except FileNotFoundError:
        return normalize({})
    try:
        return normalize(json.loads(raw))
    except (ValueError, TypeError) as exc:
        raise ValueError(f'invalid scan overrides: {exc}') from exc


def resolve(data, repo, phases, use_target_phases=True):
    """Merge the global and target phase models; a target selection replaces the requested phases."""
    data = normalize(data)
    override = data['targets'].get(repo, {})
    return {'phases': override.get('phases') or phases if use_target_phases else phases,
            'phase_models': {**data['global_phase_models'], **override.get('phase_models', {})}}


def shell(data):
    """Shell assignments for the runner: phases and one space-separated chain per phase."""
    assignments = []
    for phase, value in sorted(data['phase_models'].items()):
        chain = model_config.normalize_chain(value)
        if chain:
            assignments.append(f'phase_models[{phase}]={shlex.quote(" ".join(chain))}')
    models = ' '.join(assignments)
    return f"phases={shlex.quote(data['phases'])}{(' ' + models) if models else ''}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--repo', required=True)
    parser.add_argument('--phases', required=True)
    parser.add_argument('--target-phases', action='store_true', help='apply the target phase selection')
    parser.add_argument('--sh', action='store_true', help='print shell assignments instead of JSON')
    args = parser.parse_args()
    data = resolve(load(args.config), repo_config.normalize(args.repo), schedule_config.phases(args.phases, True),
                   use_target_phases=args.target_phases)
    print(shell(data) if args.sh else json.dumps(data))


if __name__ == '__main__':
    main()
