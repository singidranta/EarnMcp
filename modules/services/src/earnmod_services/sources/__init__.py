"""Task sources. Add a new one: subclass SourceAdapter and list it in ADAPTERS."""

from __future__ import annotations

from typing import Any

from earnmod_services.sources.base import SecretFn, SourceAdapter, SourceError, SubmitResult
from earnmod_services.sources.flru import FLruSource
from earnmod_services.sources.freelancer import FreelancerSource
from earnmod_services.sources.github import GitHubBountySource
from earnmod_services.sources.remoteok import RemoteOKSource

ADAPTERS: list[type[SourceAdapter]] = [GitHubBountySource, FreelancerSource, FLruSource, RemoteOKSource]


def build_sources(config: dict[str, Any], secret: SecretFn) -> dict[str, SourceAdapter]:
    """One adapter per known source, configured from `[modules.services.<source>]`."""
    return {cls.name: cls(dict(config.get(cls.name) or {}), secret) for cls in ADAPTERS}


__all__ = ["ADAPTERS", "SourceAdapter", "SourceError", "SubmitResult", "build_sources"]
