"""HTTP error helpers shared by the image generator and the marketplace clients."""

from __future__ import annotations

import httpx


class ProviderError(RuntimeError):
    """A remote API answered with an error (message never contains the API key)."""


def _err(resp: httpx.Response) -> str:
    try:
        body = resp.json()
        msg = body.get("message") or body.get("error") or body
    except Exception:  # noqa: BLE001
        msg = resp.text[:300]
    return f"HTTP {resp.status_code}: {msg}"
