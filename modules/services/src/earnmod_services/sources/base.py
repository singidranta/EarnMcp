"""Common interface of every task source. Each adapter is isolated: if one breaks (site changed,
rate-limited), the others keep working and the error is reported in health/sources."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx

from earnmod_services.task import Task

SecretFn = Callable[[str], "str | None"]


class SourceError(RuntimeError):
    """A clean, secret-free error message about a source."""


@dataclass
class SubmitResult:
    method: str  # "github_comment" | "freelancer_bid"
    ref: str | None = None  # comment id / bid id
    url: str | None = None
    data: dict[str, Any] = field(default_factory=dict)


class SourceAdapter(ABC):
    name: str = ""
    official: bool = True  # False = scraping / undocumented endpoint, may break any time
    kind: str = "api"  # api | rss
    # The platform's rules on automation / AI use that the user and Claude must respect.
    rules: str = ""

    def __init__(self, cfg: dict[str, Any], secret: SecretFn):
        self.cfg = cfg
        self._secret = secret

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.get("enabled", True))

    @abstractmethod
    async def fetch(self, http: httpx.AsyncClient) -> list[Task]:
        """New/open tasks from the source, normalized."""

    def prepare_text(self, task: dict[str, Any], text: str) -> str:
        """Platform-specific touches to the proposal text (e.g. Algora's `/attempt #N`)."""
        return text

    def can_submit(self, task: dict[str, Any]) -> bool:
        """True when `submit` can really post the proposal through an API right now."""
        return False

    async def submit(self, http: httpx.AsyncClient, task: dict[str, Any], text: str,
                     proposal: dict[str, Any]) -> SubmitResult:
        raise SourceError(f"{self.name}: no API submission, submit manually")

    def info(self) -> dict[str, Any]:
        return {"name": self.name, "enabled": self.enabled, "official": self.official,
                "kind": self.kind, "rules": self.rules}


def check(r: httpx.Response, source: str) -> None:
    """Raise a SourceError with a short message (never the request headers) on HTTP errors."""
    if r.status_code < 400:
        return
    hint = ""
    if r.status_code in (403, 429):
        rem = r.headers.get("x-ratelimit-remaining")
        hint = " (rate limited)" if rem == "0" or r.status_code == 429 else " (forbidden or rate limited)"
    body = r.text[:200].replace("\n", " ")
    raise SourceError(f"{source}: HTTP {r.status_code}{hint}: {body}")
