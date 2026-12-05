"""Small shared helpers: decimals, errors that tools turn into friendly dicts."""

from __future__ import annotations

import functools
import logging
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable

import httpx

from earncore.secrets import MissingSecret, mask

log = logging.getLogger("earnmcp.mod.telegram_nft")

NANO = Decimal(10) ** 9
NOT_LOGGED_IN = ("not logged in to Telegram, call telegram_nft_login_start(phone) "
                 "then telegram_nft_login_code(code)")


class NotLoggedIn(RuntimeError):
    def __init__(self, msg: str = NOT_LOGGED_IN) -> None:
        super().__init__(msg)


class FloodWait(RuntimeError):
    """Telegram asked us to wait longer than we are willing to sleep."""

    def __init__(self, seconds: int) -> None:
        super().__init__(f"Telegram flood wait: retry in {seconds} s")
        self.seconds = seconds


class MarketUnsupported(RuntimeError):
    """The market (or this operation on it) is not implemented / not verified."""


class MarketError(RuntimeError):
    """A market API answered with an error."""


def dec(x: Any) -> Decimal:
    if isinstance(x, Decimal):
        return x
    try:
        return Decimal(str(x))
    except (InvalidOperation, ValueError) as e:
        raise ValueError(f"not a number: {x!r}") from e


def fmt(d: Decimal | None) -> str | None:
    if d is None:
        return None
    s = f"{d.normalize():f}"
    return s


def nano_to_ton(n: int | str) -> Decimal:
    return Decimal(int(n)) / NANO


def ton_to_nano(t: Decimal | str | float) -> int:
    return int((dec(t) * NANO).to_integral_value())


def median(vals: list[Decimal]) -> Decimal | None:
    if not vals:
        return None
    s = sorted(vals)
    m = len(s) // 2
    return s[m] if len(s) % 2 else (s[m - 1] + s[m]) / 2


def friendly_errors(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Turn expected failures into `{"error": ...}` so Claude gets an actionable answer.
    Secrets that might sit in exception text are masked."""

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await fn(*args, **kwargs)
        except NotLoggedIn as e:
            return {"error": str(e), "logged_in": False}
        except FloodWait as e:
            return {"error": "flood_wait", "retry_after_s": e.seconds,
                    "hint": "Telegram rate limit; call again after the wait"}
        except MarketUnsupported as e:
            return {"error": "unsupported", "detail": str(e)}
        except MissingSecret as e:
            return {"error": str(e)}
        except (MarketError, ValueError, KeyError, LookupError) as e:
            return {"error": mask(f"{type(e).__name__}: {e}")}
        except httpx.HTTPError as e:
            return {"error": mask(f"network: {type(e).__name__}: {e}")}
        except Exception as e:  # noqa: BLE001  (never leak a traceback to the tool caller)
            log.exception("tool %s failed", fn.__name__)
            return {"error": mask(f"{type(e).__name__}: {e}")}

    return wrapper
