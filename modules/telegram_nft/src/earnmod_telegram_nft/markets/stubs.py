"""Markets known but NOT implemented. They exist so the interface, status and README are
honest about coverage; every operation raises MarketUnsupported.

- Tonnel (@tonnel_network_bot, gifts2.tonnel.network): listing search is public, but buying
  needs a client-side encrypted "timestamp" token derived from a secret embedded in the Mini
  App bundle; the scheme changes between releases and could not be verified from a stable
  public source, so no money operations are attempted.
- MRKT (@mrkt, api.tgmrkt.io): auth exchanges initData for a bearer token; request/response
  shapes from community clients (tgmrkts) were not verifiable against a current public spec.
"""

from __future__ import annotations

from earnmod_telegram_nft.markets.base import MarketAdapter


class StubMarket(MarketAdapter):
    implemented = frozenset()

    def __init__(self, name: str, currency: str, reason: str):
        self.name = name
        self.currency = currency
        self.reason = reason

    async def available(self) -> tuple[bool, str]:
        return False, f"not implemented: {self.reason}"


def tonnel() -> StubMarket:
    return StubMarket("tonnel", "TON", "Tonnel buy requires an undocumented encrypted token")


def mrkt() -> StubMarket:
    return StubMarket("mrkt", "TON", "MRKT API shapes not verifiable from a public source")
