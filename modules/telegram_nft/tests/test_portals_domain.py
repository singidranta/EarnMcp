"""Portals lives on portal-market.com; unreachable host -> readable MarketError."""

import httpx
import pytest

from earncore.testing import make_runtime_for_test
from tnft_fakes import login

from earnmod_telegram_nft.markets.portals import API_URL, PortalsMarket
from earnmod_telegram_nft.util import MarketError


async def _auth() -> str:
    return "query_id=x"


def _market(handler, **kw) -> PortalsMarket:
    return PortalsMarket(_auth, lambda: True, transport=httpx.MockTransport(handler),
                         min_interval=0, **kw)


async def test_requests_go_to_portal_market_com():
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if req.url.path == "/api/collections":
            return httpx.Response(200, json={"collections": [{"id": "hh", "name": "Heroic Helmet"}]})
        # the live API ignored filter_by_collections: a foreign row must be dropped
        return httpx.Response(200, json={"results": [
            {"id": "1", "name": "Vice Cream", "price": "6.81", "attributes": []},
            {"id": "2", "name": "Heroic Helmet", "price": "225", "attributes": [],
             "external_collection_number": 7}]})

    m = _market(handler)
    res = await m.list_listings("heroic helmet", limit=5)
    assert [x.item_id for x in res] == ["2"] and res[0].slug == "HeroicHelmet-7"
    assert API_URL == "https://portal-market.com/api/"
    assert {r.url.host for r in seen} == {"portal-market.com"}
    assert "collection_ids=hh" in str(seen[-1].url)
    assert seen[0].headers["Origin"] == "https://portal-market.com"
    assert seen[0].headers["Referer"] == "https://portal-market.com/"
    with pytest.raises(MarketError, match="unknown collection"):
        await m.list_listings("No Such Gift")
    await m.close()


async def test_api_url_override():
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"balance": "1.5"})

    m = _market(handler, api_url="https://mirror.example/api")
    assert [str(x) for x in await m.balances()] == ["1.5 TON"]
    assert str(seen[0].url) == "https://mirror.example/api/users/wallets/"
    assert seen[0].headers["Origin"] == "https://mirror.example"
    await m.close()


async def test_connect_error_is_readable():
    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("[Errno -2] Name or service not known", request=req)

    m = _market(handler)
    with pytest.raises(MarketError) as ei:
        await m.balances()
    msg = str(ei.value)
    assert "cannot reach portal-market.com" in msg and "Name or service not known" in msg
    st = await m.status()
    assert st["host"] == "portal-market.com" and "cannot reach" in st["last_error"]
    await m.close()


async def test_connect_error_in_module_health(make_module, http, tmp_path):
    rt, ctx = make_runtime_for_test(make_module(), tmp_path)
    await login(ctx)
    portals = ctx.module.markets["portals"]

    def down(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("could not resolve", request=req)

    await portals.close()
    portals._http = httpx.AsyncClient(base_url=API_URL, transport=httpx.MockTransport(down))
    st = (await rt.status())["modules"]["telegram_nft"]
    assert {"wallet": "portals:balance", "error": "MarketUnreachable"} in st["wallets"]
    st = (await rt.status())["modules"]["telegram_nft"]  # health runs before wallets
    assert "cannot reach portal-market.com" in st["health"]["market_errors"]["portals"]
