#!/usr/bin/env python3
"""Read recorded OpenCode usage without exposing messages or credentials."""
from __future__ import annotations

import json
import math
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote

import providers


DEFAULT_DB = Path(__file__).resolve().parent.parent / "state/opencode-v1/data/opencode/opencode.db"

# Z.AI's Coding Plan is metered in credits.  A message costs
# (input * input + cached input * cached + output * output) / 10,000 for the
# model's published multipliers.  Off-peak use is half price; peak is Monday to
# Friday 14:00-18:00 Singapore time (UTC+8).
ZAI_CREDIT_RATES = (
    ("glm-5.4", (Decimal("4.6"), Decimal("1.1"), Decimal("16"))),
    ("glm-5.3-flash", (Decimal("2.3"), Decimal("0.56"), Decimal("8"))),
    ("glm-5.3", (Decimal("6.9"), Decimal("1.7"), Decimal("24"))),
)

# OpenCode Go prices each model at list token rates and gives the plan a
# monthly dollar allowance per model.  A message allocates that share of the
# plan fee: cost = list value * monthly price / allowance.
GO_MODEL_RATES = (
    {"prefix": "deepseek-v4.1-flash", "input": Decimal("0.15"), "output": Decimal("0.60"),
     "cache_read": Decimal("0.003"), "cache_write": Decimal("0.15"),
     "allowance": {"go": Decimal("100"), "plus": Decimal("200"), "teams": Decimal("105")},
     "peak": True},
    {"prefix": "deepseek-v4-pro", "input": Decimal("0.66"), "output": Decimal("1.98"),
     "cache_read": Decimal("0.022"), "cache_write": Decimal("0.66"),
     "allowance": {"go": Decimal("15"), "plus": Decimal("60"), "teams": Decimal("20")},
     "peak": True},
    {"prefix": "glm-5.4", "input": Decimal("1.40"), "output": Decimal("4.40"),
     "cache_read": Decimal("0.26"), "cache_write": Decimal("1.40"),
     "allowance": {"go": Decimal("15"), "plus": Decimal("60"), "teams": Decimal("20")}},
    {"prefix": "glm-5.3-flash", "input": Decimal("0.15"), "output": Decimal("0.50"),
     "cache_read": Decimal("0.03"), "cache_write": Decimal("0.15"),
     "allowance": {"go": Decimal("60"), "plus": Decimal("180"), "teams": Decimal("65")}},
    {"prefix": "glm-5.3", "input": Decimal("1.40"), "output": Decimal("4.40"),
     "cache_read": Decimal("0.26"), "cache_write": Decimal("1.40"),
     "allowance": {"go": Decimal("200"), "plus": Decimal("400"), "teams": Decimal("205")}},
    {"prefix": "kimi-k3.1-pro", "input": Decimal("2.00"), "output": Decimal("10.00"),
     "cache_read": Decimal("0.20"), "cache_write": Decimal("2.00"),
     "allowance": {"go": Decimal("60"), "plus": Decimal("120"), "teams": Decimal("65")}},
)

# Fallback API list prices for a Z.AI model the credit table does not know.
TOKEN_PRICES = {
    'zai-coding-plan': {
        'input': Decimal('1.40'),
        'output': Decimal('4.40'),
        'cache_read': Decimal('0.26'),
        'cache_write': Decimal('1.40'),
    },
}
HOUR = 3600
DAY = 86400
BILLED_PROVIDERS = frozenset(TOKEN_PRICES) | {'openrouter', 'opencode-go'}
MILLION = Decimal(1_000_000)
ZAI_CREDIT_DIVISOR = Decimal(10_000)
# Twelve monthly fees for fifty-two weekly credit allowances.
WEEKS_PER_MONTH = Decimal(52) / Decimal(12)


def _count(value) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    if not math.isfinite(value) or value < 0:
        return 0
    return int(value)


def _recorded(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return Decimal(str(value))


def _usage(data) -> dict[str, int]:
    tokens = data.get('tokens') if isinstance(data, dict) else None
    tokens = tokens if isinstance(tokens, dict) else {}
    cache = tokens.get('cache') if isinstance(tokens.get('cache'), dict) else {}
    parts = {
        'input': _count(tokens.get('input')),
        'output': _count(tokens.get('output')),
        'reasoning': _count(tokens.get('reasoning')),
        'cache_read': _count(cache.get('read')),
        'cache_write': _count(cache.get('write')),
    }
    parts['total'] = max(_count(tokens.get('total')), sum(parts.values()))
    return parts


def _created_ms(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return int(value)


def _zai_rates(model: str | None):
    text = model or ''
    for prefix, rates in ZAI_CREDIT_RATES:
        if text == prefix or text.startswith(prefix + '-') or text.startswith(prefix + '/'):
            return rates
    return None


def _zai_off_peak(created: int | None) -> Decimal:
    if created is None:
        return Decimal(1)
    at = datetime.fromtimestamp(created / 1000, tz=timezone(timedelta(hours=8)))
    peak = at.weekday() < 5 and 14 <= at.hour < 18
    return Decimal(1) if peak else Decimal('0.5')


def _go_peak(created: int | None) -> Decimal:
    if created is None:
        return Decimal(1)
    at = datetime.fromtimestamp(created / 1000, tz=timezone.utc)
    peak = at.weekday() < 5 and (1 <= at.hour < 4 or 6 <= at.hour < 10)
    return Decimal(2) if peak else Decimal(1)


def _zai_subscription_cost(usage: dict[str, int], plan, model, created) -> Decimal | None:
    rates = _zai_rates(model)
    if rates is None or not isinstance(plan, dict):
        return None
    price = _recorded(plan.get('monthly_price_usd'))
    weekly = _recorded(plan.get('weekly_credits'))
    if price is None or weekly is None or weekly <= 0:
        return None
    input_rate, cached_rate, output_rate = rates
    credits = (
        usage['input'] * input_rate
        + (usage['cache_read'] + usage['cache_write']) * cached_rate
        + (usage['output'] + usage['reasoning']) * output_rate
    ) / ZAI_CREDIT_DIVISOR
    return credits * _zai_off_peak(created) * price / (weekly * WEEKS_PER_MONTH)


def _go_model_rate(model: str | None):
    text = model or ''
    for rate in sorted(GO_MODEL_RATES, key=lambda item: len(item['prefix']), reverse=True):
        if text == rate['prefix'] or text.startswith(rate['prefix'] + '-') or text.startswith(rate['prefix'] + '/'):
            return rate
    return None


def _go_subscription_cost(usage: dict[str, int], plan, model, created) -> Decimal | None:
    rate = _go_model_rate(model)
    if rate is None or not isinstance(plan, dict):
        return None
    price = _recorded(plan.get('monthly_price_usd'))
    plan_id = plan.get('plan')
    allowance = rate['allowance'].get(plan_id) if isinstance(plan_id, str) else None
    if price is None or allowance is None or allowance <= 0:
        return None
    value = (
        usage['input'] * rate['input']
        + (usage['output'] + usage['reasoning']) * rate['output']
        + (usage['cache_read'] + usage['cache_write']) * rate['cache_read']
    ) / MILLION
    if rate.get('peak'):
        value *= _go_peak(created)
    return value * price / allowance


def _subscription_cost(provider: str, usage: dict[str, int], billing) -> Decimal | None:
    """The old token-allowance fallback for a plan with no built-in rates."""
    plan = billing.get(provider) if isinstance(billing, dict) else None
    if not isinstance(plan, dict):
        return None
    price = _recorded(plan.get('monthly_price_usd'))
    tokens = _count(plan.get('monthly_tokens'))
    if price is None or tokens <= 0:
        return None
    return Decimal(usage['total']) * price / Decimal(tokens)


def _cost(provider: str, recorded, usage: dict[str, int], billing=None,
          model: str | None = None, created: int | None = None) -> Decimal:
    if provider == 'openrouter':
        return recorded if recorded is not None else Decimal(0)
    plan = billing.get(provider) if isinstance(billing, dict) else None
    if provider == 'zai-coding-plan':
        subscription = _zai_subscription_cost(usage, plan, model, created)
        if subscription is None:
            subscription = _subscription_cost(provider, usage, billing)
        if subscription is not None:
            return subscription
    elif provider == 'opencode-go':
        subscription = _go_subscription_cost(usage, plan, model, created)
        if subscription is None:
            subscription = _subscription_cost(provider, usage, billing)
        if subscription is not None:
            return subscription
    if recorded is not None and recorded > 0:
        return recorded
    prices = TOKEN_PRICES.get(provider)
    if prices is None:
        return recorded if recorded is not None else Decimal(0)
    amount = (
        usage['input'] * prices['input']
        + usage['output'] * prices['output']
        + usage['reasoning'] * prices['output']
        + usage['cache_read'] * prices['cache_read']
        + usage['cache_write'] * prices['cache_write']
    ) / MILLION
    return amount


def _rows(db: Path, workspaces: dict[str, str]):
    """Return (workspace repo, message object) for assistant messages.

    Only sessions inside a tracked workspace can contribute spend, so resolve
    each session directory once and then load just those sessions' messages.
    The usage database grows with every run; reading and parsing all of it made
    each dashboard refresh slower as targets accumulated.
    """
    if not workspaces:
        return []
    uri = f"file:{quote(str(db.resolve()), safe='/')}?mode=ro"
    result = []
    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as conn:
        resolved = {}
        sessions = {}
        for session_id, directory in conn.execute("SELECT id, directory FROM session"):
            if not isinstance(session_id, str) or not isinstance(directory, str):
                continue
            if directory not in resolved:
                resolved[directory] = workspaces.get(str(Path(directory).resolve()))
            repo = resolved[directory]
            if repo is not None:
                sessions[session_id] = repo
        ids = list(sessions)
        # Keep the IN list well below SQLite's bound-variable limit.
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            for session_id, raw in conn.execute(
                    "SELECT session_id, data FROM message WHERE session_id IN (%s)"
                    % ','.join('?' * len(chunk)), chunk):
                try:
                    data = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if not isinstance(data, dict) or data.get('role') != 'assistant':
                    continue
                provider = data.get('providerID')
                if not isinstance(provider, str) or provider not in BILLED_PROVIDERS:
                    continue
                result.append((sessions[session_id], data))
    return result


def _message(data, provider: str, billing=None):
    usage = _usage(data)
    recorded = _recorded(data.get('cost'))
    model = data.get('modelID') if isinstance(data, dict) else None
    when = data.get('time') if isinstance(data, dict) else None
    created = _created_ms(when.get('created')) if isinstance(when, dict) else None
    cost = _cost(provider, recorded, usage, billing, model, created)
    if usage['total'] == 0 and cost == 0:
        return None
    return usage, cost


def project_usage(db: Path, workspaces: dict[str, str], billing=None):
    """Estimate each workspace's cost and token use; None means unavailable."""
    try:
        rows = _rows(db, workspaces)
    except (OSError, sqlite3.Error):
        return None
    totals = defaultdict(lambda: {'cost': Decimal(0), 'tokens': 0})
    for repo, data in rows:
        provider = data['providerID']
        parsed = _message(data, provider, billing)
        if parsed is None:
            continue
        usage, cost = parsed
        totals[repo]['cost'] += cost
        totals[repo]['tokens'] += usage['total']
    return {repo: {'estimated_usd': float(item['cost']), 'tokens': item['tokens']}
            for repo, item in totals.items()}


def project_spend(db: Path, workspaces: dict[str, str], billing=None) -> dict[str, float] | None:
    """Sum each assistant message once, including child sessions, by workspace.

    None means the database is unavailable or incompatible, not zero spend.
    Only exact workspace directories are attributed; unrelated sessions are ignored.
    """
    usage = project_usage(db, workspaces, billing)
    if usage is None:
        return None
    return {repo: item['estimated_usd'] for repo, item in usage.items()}


def combined_usage(sources: dict[Path, dict[str, str]], billing=None):
    totals = defaultdict(lambda: {'cost': Decimal(0), 'tokens': 0})
    for db, workspaces in sources.items():
        amounts = project_usage(db, workspaces, billing)
        if amounts is None:
            return None
        for repo, item in amounts.items():
            totals[repo]['cost'] += Decimal(str(item['estimated_usd']))
            totals[repo]['tokens'] += item['tokens']
    return {repo: {'estimated_usd': float(item['cost']), 'tokens': item['tokens']}
            for repo, item in totals.items()} if sources else None


def combined_spend(sources: dict[Path, dict[str, str]], billing=None) -> dict[str, float] | None:
    usage = combined_usage(sources, billing)
    if usage is None:
        return None
    return {repo: item['estimated_usd'] for repo, item in usage.items()}


def total_project_spend(spend: dict[str, float] | None) -> float | None:
    return None if spend is None else float(sum(Decimal(str(amount)) for amount in spend.values()))


def _bucket_seconds(span: int) -> int:
    for limit, bucket in (
        (3 * DAY, HOUR),
        (7 * DAY, 3 * HOUR),
        (14 * DAY, 6 * HOUR),
        (30 * DAY, 12 * HOUR),
        (90 * DAY, DAY),
        (365 * DAY, 7 * DAY),
    ):
        if span <= limit:
            return bucket
    return 30 * DAY


def usage_history(sources: dict[Path, dict[str, str]], billing=None):
    """Build a public, per-model token and estimated-cost time series.

    Only model IDs, bucket timestamps, token counts and estimated costs leave
    this function. Workspace paths, messages, sessions and project names stay
    private.
    """
    events = []
    models = {}
    for db, workspaces in sources.items():
        try:
            rows = _rows(db, workspaces)
        except (OSError, sqlite3.Error):
            continue
        for _repo, data in rows:
            provider, model = data['providerID'], data.get('modelID')
            if not isinstance(model, str) or not model:
                continue
            parsed = _message(data, provider, billing)
            if parsed is None:
                continue
            when = data.get('time')
            created = when.get('created') if isinstance(when, dict) else None
            if isinstance(created, bool) or not isinstance(created, (int, float)) or not math.isfinite(created) or created <= 0:
                continue
            ts = int(created) // 1000
            model_id = f'{provider}/{model}'
            models[model_id] = {'id': model_id, 'entrypoint': provider, 'provider': provider, 'model': model}
            events.append((ts, model_id, parsed[0], parsed[1]))
    if not events:
        return {'bucket_seconds': HOUR, 'start': None, 'end': None,
                'models': [], 'points': [], 'totals': {'tokens': 0, 'estimated_usd': 0.0}}

    first, last = min(event[0] for event in events), max(event[0] for event in events)
    bucket = _bucket_seconds(last - first)
    start, end = first - first % bucket, last - last % bucket
    buckets = list(range(start, end + bucket, bucket))
    points = {(ts, model_id): {'tokens': 0, 'input': 0, 'output': 0, 'reasoning': 0,
                               'cache_read': 0, 'cache_write': 0, 'estimated_usd': Decimal(0)}
              for ts in buckets for model_id in models}
    totals = {'tokens': 0, 'estimated_usd': Decimal(0)}
    for ts, model_id, usage, cost in events:
        item = points[(ts - ts % bucket, model_id)]
        item['tokens'] += usage['total']
        for field in ('input', 'output', 'reasoning', 'cache_read', 'cache_write'):
            item[field] += usage[field]
        item['estimated_usd'] += cost
        totals['tokens'] += usage['total']
        totals['estimated_usd'] += cost
    rows = []
    for ts in buckets:
        for model_id in sorted(models):
            item = points[(ts, model_id)]
            rows.append({
                'ts': ts, 'model': model_id, 'tokens': item['tokens'],
                'input': item['input'], 'output': item['output'], 'reasoning': item['reasoning'],
                'cache_read': item['cache_read'], 'cache_write': item['cache_write'],
                'estimated_usd': float(item['estimated_usd']),
            })
    return {
        'bucket_seconds': bucket,
        'start': start,
        'end': end,
        'models': [models[model_id] for model_id in sorted(models)],
        'points': rows,
        'totals': {'tokens': totals['tokens'], 'estimated_usd': float(totals['estimated_usd'])},
    }
