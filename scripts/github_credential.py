"""The private desk and remediation worker share one per-user GitHub credential."""
import os
import tempfile
from pathlib import Path


def path():
    return Path(os.environ.get('XDG_CONFIG_HOME', Path.home() / '.config')) / 'tokens-4-patches/github.token'


def worker_token():
    try:
        return path().read_text().strip()
    except FileNotFoundError:
        return os.environ.get('GITHUB_TOKEN', '').strip()


def preview():
    """Describe only the GUI-managed token; never fall back to an environment secret."""
    try:
        value = path().read_text().strip()
    except FileNotFoundError:
        return None
    suffix = value[-4:] if len(value) >= 16 and all('!' <= ch <= '~' for ch in value) else ''
    return '••••' + suffix


def store(token):
    target = path()
    if token is None:
        target.unlink(missing_ok=True)
        return
    if not isinstance(token, str) or not 16 <= len(token) <= 512 or not all('!' <= c <= '~' for c in token):
        raise ValueError('Enter a GitHub token without whitespace.')
    target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, mode='w', delete=False) as out:
        try:
            out.write(token + '\n')
            out.flush()
            os.replace(out.name, target)
        finally:
            Path(out.name).unlink(missing_ok=True)
