"""Secrets access. Values come from the environment; .env is loaded by config and re-read live.

`.env` is watched: when its mtime/size changes, the next `get_secret` (at most once per
second) re-reads it, so a key the user adds to .env works without restarting the MCP server.
Precedence is unchanged: a variable set in the real process environment (not by .env) always
wins over .env; only keys that .env put into os.environ are updated or removed by a re-read.

Every secret read through here is registered with a logging filter that masks it,
so a token that slips into a log line or exception text is replaced by `***`.
Never return secrets from tools.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path

_known: set[str] = set()

# --- live .env ---------------------------------------------------------------
_lock = threading.Lock()
_MIN_INTERVAL = 1.0  # seconds between stat() checks of the .env file
_dotenv_path: Path | None = None  # the file being watched (last one loaded)
_dotenv_sig: tuple | None = None  # (mtime_ns, size, inode) at the last read
_last_check = 0.0
# key -> (path it came from, value we wrote into os.environ). A key is "ours" only while
# os.environ still holds exactly that value, so anything set from outside keeps precedence.
_from_dotenv: dict[str, tuple[Path, str]] = {}


def parse_dotenv(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip("'\"")
    return out


def _sig(path: Path) -> tuple | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size, st.st_ino)


def _apply(path: Path, sig: tuple | None) -> None:
    """Merge `path` into os.environ (caller holds _lock)."""
    global _dotenv_sig
    try:
        values = parse_dotenv(path.read_text()) if sig is not None else {}
    except OSError:
        values = {}
    _dotenv_sig = sig
    for k, v in values.items():
        cur = os.environ.get(k)
        mine = _from_dotenv.get(k)
        if cur is None or (mine is not None and cur == mine[1]):
            os.environ[k] = v
            _from_dotenv[k] = (path, v)
        # else: set outside .env (real environment) -> it keeps precedence, as before
    for k, (p, v) in list(_from_dotenv.items()):
        if p == path and k not in values:  # removed from .env
            if os.environ.get(k) == v:
                os.environ.pop(k, None)
            del _from_dotenv[k]


def load_dotenv(path: str | Path) -> None:
    """Load .env into os.environ without overriding real environment variables, and
    watch it so later edits are picked up by get_secret()."""
    global _dotenv_path, _last_check
    path = Path(path).expanduser().resolve()
    with _lock:
        _dotenv_path = path
        _last_check = time.monotonic()
        _apply(path, _sig(path))


def refresh_dotenv(force: bool = False) -> bool:
    """Re-read the watched .env if it changed. Cheap: one stat() at most once per second.
    Returns True when it was re-read."""
    global _last_check
    if _dotenv_path is None:
        return False
    now = time.monotonic()
    if not force and now - _last_check < _MIN_INTERVAL:
        return False
    with _lock:
        if not force and now - _last_check < _MIN_INTERVAL:
            return False
        _last_check = now
        sig = _sig(_dotenv_path)
        if sig == _dotenv_sig:
            return False
        _apply(_dotenv_path, sig)
        return True


class MaskSecretsFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if _known:
            msg = record.getMessage()
            for s in _known:
                if s in msg:
                    msg = msg.replace(s, "***")
            record.msg, record.args = msg, ()
        return True


def install_log_masking() -> None:
    root = logging.getLogger()
    if not any(isinstance(f, MaskSecretsFilter) for f in root.filters):
        root.addFilter(MaskSecretsFilter())
    for h in root.handlers:
        if not any(isinstance(f, MaskSecretsFilter) for f in h.filters):
            h.addFilter(MaskSecretsFilter())


def mask(text: str) -> str:
    for s in _known:
        text = text.replace(s, "***")
    return text


class MissingSecret(RuntimeError):
    pass


def get_secret(key: str, required: bool = True, default: str | None = None) -> str | None:
    refresh_dotenv()
    val = os.environ.get(key, default)
    if val is None or val == "":
        if required:
            raise MissingSecret(f"secret {key} is not set (put it in .env; picked up live, no restart needed)")
        return None
    if len(val) >= 6:
        _known.add(val)
    return val
