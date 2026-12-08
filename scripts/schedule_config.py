"""Read and write the scanner schedule (config/schedule.json).

The scheduler re-reads this file every few seconds, so edits from the private
dashboard take effect without a restart. Defaults keep the scheduler idle and
advisory submission in preview mode.
"""
import argparse
import json
import os
import shlex
import tempfile
from pathlib import Path

DEFAULTS = {'enabled': False, 'interval_minutes': 360, 'phases': '1 2 3 4', 'jobs': 1, 'run_on_start': True,
            'submit_advisories': False, 'advisory_mode': 'report', 'advisory_dry_run': True,
            'max_advisories_per_cycle': 1, 'advisory_min_severity': 'medium',
            'advisory_min_confidence': 'high'}
VALID_PHASES = frozenset('123456')
VALID_MODES = frozenset({'report', 'advisory'})
VALID_SEVERITIES = ('info', 'low', 'medium', 'high', 'critical')
VALID_CONFIDENCES = ('low', 'medium', 'high', 'confirmed')
BOOLEANS = {'1': True, 'true': True, 'yes': True, 'on': True, '0': False, 'false': False, 'no': False, 'off': False}


def as_bool(value, default, strict):
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in BOOLEANS:
        return BOOLEANS[value.strip().lower()]
    if strict:
        raise ValueError(f'expected a boolean, got {value!r}')
    return default


def as_int(value, default, low, high, strict):
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        value = None
    try:
        number = int(str(value).strip()) if value is not None else default
    except ValueError:
        if strict:
            raise ValueError(f'expected an integer, got {value!r}') from None
        return default
    if not low <= number <= high:
        if strict:
            raise ValueError(f'expected {low}..{high}, got {number}')
        return default
    return number


def phases(value, strict):
    """Return the selection in ascending phase order, without duplicates.

    CodeCome's phases build on each other, so a selection such as "1 3 4 5 6 2"
    must not be run in that order. Sorting here also keeps a phase that was
    unchecked and checked again from moving to the end of the saved list.
    """
    parts = ([str(item).strip() for item in value] if isinstance(value, (list, tuple))
             else str(value or '').replace(',', ' ').split())
    parts = [part for part in parts if part]
    if not parts:
        if strict:
            raise ValueError('phases must not be empty')
        return DEFAULTS['phases']
    for part in parts:
        if part not in VALID_PHASES:
            if strict:
                raise ValueError(f'invalid phase {part!r}; expected 1..6')
            return DEFAULTS['phases']
    return ' '.join(sorted(dict.fromkeys(parts), key=int))


def normalize(data, strict=False):
    data = data if isinstance(data, dict) else {}
    out = dict(DEFAULTS)
    for field in ('enabled', 'run_on_start', 'submit_advisories', 'advisory_dry_run'):
        out[field] = as_bool(data.get(field, out[field]), out[field], strict)
    out['interval_minutes'] = as_int(data.get('interval_minutes', out['interval_minutes']), out['interval_minutes'], 5, 10080, strict)
    out['jobs'] = as_int(data.get('jobs', out['jobs']), out['jobs'], 1, 8, strict)
    out['max_advisories_per_cycle'] = as_int(data.get('max_advisories_per_cycle', out['max_advisories_per_cycle']),
                                             out['max_advisories_per_cycle'], 1, 10, strict)
    out['phases'] = phases(data.get('phases', out['phases']), strict)
    mode = str(data.get('advisory_mode', out['advisory_mode'])).strip().lower()
    if mode not in VALID_MODES and strict:
        raise ValueError(f'advisory_mode must be one of {sorted(VALID_MODES)}')
    out['advisory_mode'] = mode if mode in VALID_MODES else DEFAULTS['advisory_mode']
    for field, allowed in (('advisory_min_severity', VALID_SEVERITIES),
                           ('advisory_min_confidence', VALID_CONFIDENCES)):
        value = str(data.get(field, out[field])).strip().lower()
        if value not in allowed:
            if strict:
                raise ValueError(f'{field} must be one of {list(allowed)}')
            value = DEFAULTS[field]
        out[field] = value
    return out


def load(path):
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        data = {}
    return normalize(data)


def save(path, data):
    normalized = normalize(data, strict=True)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + '.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as out:
            out.write(json.dumps(normalized, indent=2, sort_keys=True) + '\n')
            out.flush()
            os.fsync(out.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return normalized


def shell(data):
    """Shell assignments for the runner; every value is a normalized boolean, integer or slug."""
    return ' '.join(f'{key}={shlex.quote(str(value).lower() if isinstance(value, bool) else str(value))}'
                    for key, value in data.items())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('command', choices=('show', 'json', 'sh'))
    parser.add_argument('assignment', nargs='*', help='key=value pairs to save before showing')
    args = parser.parse_args()
    if args.assignment:
        data = load(args.config)
        for item in args.assignment:
            key, separator, value = item.partition('=')
            if not separator or key not in DEFAULTS:
                parser.error(f'expected key=value for {sorted(DEFAULTS)}')
            data[key] = int(value) if key in ('interval_minutes', 'jobs', 'max_advisories_per_cycle') else value
        save(args.config, data)
    data = load(args.config)
    if args.command == 'show':
        for key in DEFAULTS:
            print(f'{key:<24} {data[key]}')
    elif args.command == 'json':
        print(json.dumps(data, sort_keys=True))
    else:
        print(shell(data))


if __name__ == '__main__':
    main()
