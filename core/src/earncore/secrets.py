"""Secrets access. Values come from the environment (.env is loaded by config).

Every secret read through here is registered with a logging filter that masks it,
so a token that slips into a log line or exception text is replaced by `***`.
Never return secrets from tools.
"""

from __future__ import annotations

import logging
import os

_known: set[str] = set()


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
    val = os.environ.get(key, default)
    if val is None or val == "":
        if required:
            raise MissingSecret(f"secret {key} is not set (put it in .env)")
        return None
    if len(val) >= 6:
        _known.add(val)
    return val
