"""
Read (and, for install.py, write) secrets in 1Password via the `op` CLI.

The bot runs headless under launchd, where the desktop app's Touch ID
unlock can't be answered. So the bot only ever calls `op` with a
1Password *service account* token, taken from (first match wins):

  1. OP_SERVICE_ACCOUNT_TOKEN in the process environment, or
  2. a token file — bot_config.json onepassword.service_account_token_file,
     default ~/.config/yoto-manager/op-service-account-token — which must
     be chmod 600.

None of the launchd agents on this Mac set OP_SERVICE_ACCOUNT_TOKEN (checked
2026-10-27), so the token file is the mechanism; it also keeps the token out
of the plist and needs no launchd reload. install.py, which runs in a
terminal, may fall back to the desktop app (allow_desktop=True) — e.g. to
write the refresh token when the service account is read-only.

Secret values are cached in memory per op:// reference for the life of the
process and are never logged, printed, or included in exception text —
errors carry the reference and op's own stderr only.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Optional

OP_CANDIDATES = ('/opt/homebrew/bin/op', '/usr/local/bin/op')
DEFAULT_TOKEN_FILE = '~/.config/yoto-manager/op-service-account-token'

# op://vault/item/field or op://vault/item/section/field
REF_RE = re.compile(r'^op://([^/]+)/([^/]+)/(?:([^/]+)/)?([^/]+)$')


class OnePasswordError(RuntimeError):
    pass


_cache: dict = {}
_cache_lock = threading.Lock()


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


def op_binary() -> Optional[str]:
    # launchd's PATH is minimal, so look in the Homebrew locations too.
    return shutil.which('op') or next((p for p in OP_CANDIDATES if Path(p).exists()), None)


def parse_ref(ref: str) -> tuple:
    """'op://Vault/Item/field' → (vault, item, section or None, field)."""
    m = REF_RE.match(ref or '')
    if not m:
        raise OnePasswordError(f'not a valid 1Password reference: {ref!r} '
                               '(expected op://Vault/Item/field)')
    return m.group(1), m.group(2), m.group(3), m.group(4)


def token_file(cfg: dict) -> Path:
    path = (cfg.get('onepassword') or {}).get('service_account_token_file') or DEFAULT_TOKEN_FILE
    return Path(path).expanduser()


def op_env(cfg: dict, allow_desktop: bool = False) -> dict:
    """Environment for an `op` subprocess, carrying the service-account token."""
    env = dict(os.environ)
    if env.get('OP_SERVICE_ACCOUNT_TOKEN'):
        return env
    p = token_file(cfg)
    if p.exists():
        if p.stat().st_mode & 0o077:
            raise OnePasswordError(f'{p} can be read by other users — run: chmod 600 "{p}"')
        tok = p.read_text().strip()
        if tok:
            env['OP_SERVICE_ACCOUNT_TOKEN'] = tok
            return env
    if allow_desktop:
        return env
    raise OnePasswordError(
        'no 1Password service-account token: save it to '
        f'{p} (chmod 600) or set OP_SERVICE_ACCOUNT_TOKEN for the service'
    )


def _run(args: list, cfg: dict, stdin: Optional[str] = None,
         allow_desktop: bool = False, timeout: int = 30,
         env: Optional[dict] = None) -> subprocess.CompletedProcess:
    binary = op_binary()
    if not binary:
        raise OnePasswordError('1Password CLI (op) is not installed — brew install 1password-cli')
    try:
        return subprocess.run(
            [binary, *args], input=stdin, capture_output=True, text=True,
            timeout=timeout, env=env if env is not None else op_env(cfg, allow_desktop),
            stdin=None if stdin is not None else subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        raise OnePasswordError(f'`op {args[0]}` timed out after {timeout}s '
                               '(waiting for a 1Password unlock?)') from None


def _stderr(r: subprocess.CompletedProcess) -> str:
    lines = (r.stderr or '').strip().splitlines()
    return (lines[-1] if lines else f'exit code {r.returncode}')[:200]


def op_read(ref: str, cfg: dict, allow_desktop: bool = False) -> str:
    """Resolve one op:// reference. Cached in memory after the first read."""
    parse_ref(ref)
    with _cache_lock:
        if ref in _cache:
            return _cache[ref]
    r = _run(['read', '--no-newline', ref], cfg, allow_desktop=allow_desktop)
    if r.returncode != 0:
        raise OnePasswordError(f'op could not read {ref}: {_stderr(r)}')
    value = (r.stdout or '').strip()
    if not value:
        raise OnePasswordError(f'{ref} is empty in 1Password')
    with _cache_lock:
        _cache[ref] = value
    return value


def op_set_field(ref: str, value: str, cfg: dict, allow_desktop: bool = False,
                 env: Optional[dict] = None) -> None:
    """Create or overwrite the concealed field `ref` points at.

    The item is fetched as JSON, edited in memory, and piped back to
    `op item edit` on stdin — never put on the command line, where other
    processes could see it (op's own --help warns about that).
    """
    vault, item, section, field = parse_ref(ref)
    r = _run(['item', 'get', item, '--vault', vault, '--format', 'json'], cfg,
             allow_desktop=allow_desktop, env=env)
    if r.returncode != 0:
        raise OnePasswordError(f'op could not open item {item!r} in vault {vault!r}: {_stderr(r)}')
    data = json.loads(r.stdout)
    fields = data.setdefault('fields', [])

    def _section_matches(f: dict) -> bool:
        label = (f.get('section') or {}).get('label') or (f.get('section') or {}).get('id')
        return label == section if section else not label or label == 'add more'

    target = next((f for f in fields if f.get('label') == field and _section_matches(f)), None)
    if target is None:
        target = {'id': field, 'label': field, 'type': 'CONCEALED'}
        if section:
            sec = next((s for s in data.get('sections', []) if s.get('label') == section), None)
            if sec is None:
                sec = {'id': section, 'label': section}
                data.setdefault('sections', []).append(sec)
            target['section'] = {'id': sec['id'], 'label': section}
        fields.append(target)
    target['value'] = value
    target['type'] = 'CONCEALED'

    r = _run(['item', 'edit', item, '--vault', vault], cfg, stdin=json.dumps(data),
             allow_desktop=allow_desktop, env=env)
    if r.returncode != 0:
        raise OnePasswordError(f'op could not save {ref}: {_stderr(r)}')
    with _cache_lock:
        _cache[ref] = value


def check_ref(ref: str, cfg: dict, allow_desktop: bool = False) -> tuple:
    """For install.py: (ok, detail) without exposing the value — detail is
    a length or op's error."""
    try:
        return True, f'{len(op_read(ref, cfg, allow_desktop))} chars'
    except OnePasswordError as e:
        return False, str(e)
