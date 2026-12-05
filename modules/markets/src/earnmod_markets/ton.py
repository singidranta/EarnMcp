"""Read-only TON ecosystem data behind adapters: TonAPI, STON.fi, DeDust.

Endpoints (public, checked 2026-12):
- TonAPI   GET https://tonapi.io/v2/rates?tokens=<a,b>&currencies=usd,ton
           GET https://tonapi.io/v2/jettons/<address>         (optional Bearer key)
- STON.fi  GET https://api.ston.fi/v1/assets/<address>          (TON = 0:000...0)
           GET https://api.ston.fi/v1/pools/by_market/<a>/<b>   (TON = pTON address)
- DeDust   GET https://api.dedust.io/v2/pools                   (full list, ~25 MB: cached)
           GET https://api.dedust.io/v2/assets
DeDust's pool list reserves can lag the chain: compare sources before acting.
If an API changes, only its adapter breaks; the tools report per-source errors.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

TON = "TON"
PTON_V1 = "EQCM3B12QK1e4yZSf8GtBRT0aLMNyEsBc_DhVfRRtOEffLez"
TON_ZERO = "EQ" + "A" * 43 + "M9c"  # zero address used by STON.fi for native TON
STON_TON_ASSET = "0:" + "0" * 64  # STON.fi asset id of native TON
TON_ALIASES = {TON, PTON_V1, TON_ZERO, STON_TON_ASSET, "NATIVE"}
USDT_TON = "EQCxE6mUtQJKFnGfaROTKOt1lZbDiiX1kCixRv7Nw2Id_sDs"


def is_ton(addr: str) -> bool:
    return addr.upper() in TON_ALIASES or addr in TON_ALIASES


class Http:
    """httpx wrapper: timeout, one retry on 429/5xx, JSON."""

    def __init__(self, client: httpx.AsyncClient | None = None, timeout: float = 20.0):
        self._client = client
        self._timeout = timeout

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._timeout,
                                             headers={"User-Agent": "earnmcp-markets/0.1"})
        return self._client

    async def get_json(self, url: str, params: dict[str, Any] | None = None,
                       headers: dict[str, str] | None = None) -> Any:
        for attempt in range(2):
            r = await self.client.get(url, params=params, headers=headers)
            if r.status_code in (429, 500, 502, 503, 504) and attempt == 0:
                await asyncio.sleep(1.0)
                continue
            r.raise_for_status()
            return r.json()
        raise RuntimeError("unreachable")

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None


class TonApi:
    def __init__(self, http: Http, base: str = "https://tonapi.io", api_key: str | None = None):
        self.http, self.base, self._key = http, base.rstrip("/"), api_key

    def _headers(self) -> dict[str, str] | None:
        return {"Authorization": f"Bearer {self._key}"} if self._key else None

    async def rates(self, tokens: list[str], currencies: tuple[str, ...] = ("usd", "ton")) -> dict[str, Any]:
        toks = ["ton" if is_ton(t) else t for t in tokens]
        data = await self.http.get_json(f"{self.base}/v2/rates",
                                        {"tokens": ",".join(toks), "currencies": ",".join(currencies)},
                                        self._headers())
        out = {}
        for t, orig in zip(toks, tokens):
            r = (data.get("rates") or {}).get(t) or (data.get("rates") or {}).get(t.upper())
            if r is not None:
                out[orig] = {"prices": r.get("prices", {}), "diff_24h": r.get("diff_24h", {}),
                             "diff_7d": r.get("diff_7d", {})}
        return out

    async def jetton(self, address: str) -> dict[str, Any]:
        d = await self.http.get_json(f"{self.base}/v2/jettons/{address}", headers=self._headers())
        meta = d.get("metadata") or {}
        return {"address": address, "name": meta.get("name"), "symbol": meta.get("symbol"),
                "decimals": int(meta.get("decimals") or 9), "total_supply": d.get("total_supply"),
                "holders_count": d.get("holders_count"), "verification": d.get("verification"),
                "mintable": d.get("mintable")}


def cp_quote(reserve_in: float, reserve_out: float, amount_in: float, fee: float) -> dict[str, Any]:
    """Constant-product swap estimate (x*y=k) with fee taken from the input."""
    if reserve_in <= 0 or reserve_out <= 0:
        return {"error": "empty pool"}
    x = amount_in * (1 - fee)
    out = reserve_out * x / (reserve_in + x)
    spot = reserve_out / reserve_in
    return {"amount_in": amount_in, "amount_out": out,
            "spot_price": spot, "effective_price": out / amount_in if amount_in else None,
            "price_impact_pct": round((1 - (out / amount_in) / spot) * 100, 4) if amount_in else 0.0}


class StonFi:
    def __init__(self, http: Http, base: str = "https://api.ston.fi"):
        self.http, self.base = http, base.rstrip("/")
        self._assets: dict[str, dict[str, Any]] = {}

    async def asset(self, address: str) -> dict[str, Any]:
        if is_ton(address):
            address = STON_TON_ASSET
        if address not in self._assets:
            d = await self.http.get_json(f"{self.base}/v1/assets/{address}")
            self._assets[address] = d.get("asset", d)
        return self._assets[address]

    async def _decimals(self, address: str) -> int:
        if is_ton(address):
            return 9
        return int((await self.asset(address)).get("decimals") or 9)

    async def pools(self, a: str, b: str) -> list[dict[str, Any]]:
        aa = PTON_V1 if is_ton(a) else a
        bb = PTON_V1 if is_ton(b) else b
        d = await self.http.get_json(f"{self.base}/v1/pools/by_market/{aa}/{bb}")
        out = []
        for p in d.get("pool_list", []):
            if p.get("deprecated"):
                continue
            t0, t1 = p["token0_address"], p["token1_address"]
            d0, d1 = await self._decimals(t0), await self._decimals(t1)
            r0, r1 = int(p["reserve0"]) / 10 ** d0, int(p["reserve1"]) / 10 ** d1
            # orient so that reserves are (a, b)
            a_is_0 = (is_ton(a) and is_ton(t0)) or t0 == a
            ra, rb = (r0, r1) if a_is_0 else (r1, r0)
            fee_bps = (int(p.get("lp_fee") or 0) + int(p.get("protocol_fee") or 0)) / 100
            out.append({"dex": "stonfi", "address": p["address"], "reserve_a": ra, "reserve_b": rb,
                        "price_a_in_b": rb / ra if ra else None, "fee_pct": fee_bps,
                        "tvl_usd": float(p.get("lp_total_supply_usd") or 0) or None,
                        "volume_24h_usd": float(p.get("volume_24h_usd") or 0) or None})
        return out


class DeDust:
    def __init__(self, http: Http, base: str = "https://api.dedust.io", ttl: float = 900.0):
        self.http, self.base, self.ttl = http, base.rstrip("/"), ttl
        self._pools: tuple[float, list[dict[str, Any]]] | None = None
        self._assets: tuple[float, dict[str, dict[str, Any]]] | None = None

    async def _all_pools(self) -> list[dict[str, Any]]:
        if self._pools is None or time.time() - self._pools[0] > self.ttl:
            self._pools = (time.time(), await self.http.get_json(f"{self.base}/v2/pools"))
        return self._pools[1]

    async def assets(self) -> dict[str, dict[str, Any]]:
        if self._assets is None or time.time() - self._assets[0] > self.ttl:
            lst = await self.http.get_json(f"{self.base}/v2/assets")
            self._assets = (time.time(), {(TON if a.get("type") == "native" else a.get("address")): a
                                          for a in lst})
        return self._assets[1]

    @staticmethod
    def _key(asset: dict[str, Any]) -> str:
        return TON if asset.get("type") == "native" else asset.get("address", "")

    async def pools(self, a: str, b: str) -> list[dict[str, Any]]:
        ka = TON if is_ton(a) else a
        kb = TON if is_ton(b) else b
        assets = await self.assets()
        out = []
        for p in await self._all_pools():
            keys = [self._key(x) for x in p.get("assets", [])]
            if sorted(keys) != sorted([ka, kb]):
                continue
            res = [int(r) for r in p.get("reserves", ["0", "0"])]
            if not all(res):
                continue
            dec = []
            for x, k in zip(p["assets"], keys):
                md = x.get("metadata") or assets.get(k) or {}
                dec.append(int(md.get("decimals") or 9))
            r = [res[i] / 10 ** dec[i] for i in range(2)]
            ra, rb = (r[0], r[1]) if keys[0] == ka else (r[1], r[0])
            out.append({"dex": "dedust", "address": p["address"], "type": p.get("type"),
                        "reserve_a": ra, "reserve_b": rb, "price_a_in_b": rb / ra if ra else None,
                        "fee_pct": float(p.get("tradeFee") or 0)})
        return out
