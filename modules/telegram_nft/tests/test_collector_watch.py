"""Background collector: runs from the start when logged in, persists its schedule across
restarts (no re-collect while the last snapshot is fresh), and the auto watch-list."""

import asyncio
import time
from decimal import Decimal

from earncore.runtime import Runtime
from earncore.storage import Storage
from earncore.testing import RecordingChannel, ctx_tool, make_config, run_job
from telethon.tl import types
from tnft_fakes import login

from earnmod_telegram_nft.collector import AUTO_KEY, LAST_KEY, affordable, per_trade_budget

JOB = "telegram_nft.collector"


def runtime(make_module, tmp_path, storage=None, **mod_cfg):
    cfg = {"markets": ["telegram"], **mod_cfg}
    rt = Runtime(make_config(tmp_path, modules={"telegram_nft": cfg}),
                 storage=storage or Storage(":memory:"), channels=[RecordingChannel()])
    ctx = rt.add_module(make_module())
    assert ctx is not None, rt.errors
    return rt, ctx


def n_rows(ctx) -> int:
    return ctx.store.query("SELECT COUNT(*) AS n FROM {t:listings}")[0]["n"]


def gift(gid, title, floor, on_resale):
    return types.StarGift(id=gid, sticker=types.DocumentEmpty(id=gid), stars=100, convert_stars=80,
                          title=title, availability_resale=on_resale, availability_total=10000,
                          resell_min_stars=floor, limited=True)


async def test_collector_runs_at_start_when_logged_in(make_module, tmp_path):
    rt, ctx = runtime(make_module, tmp_path, watch_collections=["Plush Pepe"])
    assert rt.scheduler.jobs[JOB].run_at_start is True
    assert rt.scheduler.jobs[JOB].interval <= 60  # ticks often, collects every collect_every_s

    # not logged in: skip, record nothing, nothing marked as collected
    assert "login" in (await ctx.module.collector_tick(ctx, 900))["skipped"]
    assert n_rows(ctx) == 0 and ctx.store.get(LAST_KEY) is None

    await login(ctx)
    rt.scheduler.start()  # the real loop: first tick right away, in a task (startup not blocked)
    try:
        for _ in range(50):
            if ctx.store.get(LAST_KEY):
                break
            await asyncio.sleep(0.01)
    finally:
        await rt.scheduler.stop()
    last = ctx.store.get(LAST_KEY)
    assert last and last["rows"] == 6 and last["collections"] == ["Plush Pepe"]
    assert n_rows(ctx) == 6
    health = await ctx.module.health(ctx)
    assert health["collector"]["last_run"] == last["ts"]
    assert health["collector"]["watch_collections"] == ["Plush Pepe"]
    assert health["collector"]["last_snapshot_age_s"] is not None


async def test_restart_skips_when_snapshot_fresh(make_module, world, tmp_path):
    st = Storage(":memory:")
    rt, ctx = runtime(make_module, tmp_path, storage=st, watch_collections=["Plush Pepe"])
    await login(ctx)
    await run_job(rt, JOB)
    assert n_rows(ctx) == 6

    # "restart": a new runtime + module on the same database
    rt2, ctx2 = runtime(make_module, tmp_path, storage=st, watch_collections=["Plush Pepe"])
    assert ctx2.module.collect_state["last_run"] == ctx.store.get(LAST_KEY)["ts"]  # survives restart
    await login(ctx2)
    calls = len(world.calls)
    res = await ctx2.module.collector_tick(ctx2, 900)
    assert "next in" in res["skipped"]
    assert n_rows(ctx2) == 6 and len(world.calls) == calls  # no market requests at all

    # once the snapshot is older than the interval it collects again
    ctx2.store.set(LAST_KEY, {**ctx2.store.get(LAST_KEY), "ts": int(time.time()) - 1000})
    res = await ctx2.module.collector_tick(ctx2, 900)
    assert res["rows"] == 6 and n_rows(ctx2) == 12

    # a manual partial collection (one collection) does not reset the schedule
    before = ctx2.store.get(LAST_KEY)["ts"]
    ctx2.store.set(LAST_KEY, {**ctx2.store.get(LAST_KEY), "ts": before - 2000})
    await ctx_tool(ctx2, "collect_now")(collections=["Plush Pepe"])
    assert ctx2.store.get(LAST_KEY)["ts"] == before - 2000


async def test_restart_without_stored_time_uses_newest_snapshot(make_module, tmp_path):
    st = Storage(":memory:")
    rt, ctx = runtime(make_module, tmp_path, storage=st, watch_collections=["Plush Pepe"])
    await login(ctx)
    await run_job(rt, JOB)
    ctx.store.delete(LAST_KEY)  # e.g. snapshots written by an older version
    assert "next in" in (await ctx.module.collector_tick(ctx, 900))["skipped"]


async def test_auto_watch_list_excludes_above_budget(make_module, world, tmp_path):
    world.gift_types = [
        gift(111, "Plush Pepe", 900, 420),          # explicit; affordable
        gift(201, "Cheap Liquid", 300, 500),
        gift(202, "Cheap Thin", 200, 5),            # too few listings
        gift(203, "Pricey Liquid", 50000, 900),     # above budget
        gift(204, "Durov's Cap", 400000, 300),      # explicit, far above budget
        gift(205, "Mid Liquid", 950, 60),
        gift(206, "Another Cheap", 100, 30),
    ]
    rt, ctx = runtime(make_module, tmp_path, watch_collections=["Plush Pepe", "Durov's Cap"],
                      watch_auto=True, watch_auto_max=2, watch_auto_min_listings=20,
                      max_price={"STARS": 3000, "TON": 20}, limits={"per_action": {"STARS": 1000}})
    # not logged in: nothing to choose from yet, explicit list still watched
    wl = await ctx.module.watch.resolve(ctx.config)
    assert wl["collections"] == ["Plush Pepe", "Durov's Cap"] and wl["auto"] == []
    assert "not logged in" in wl["auto_note"]

    await login(ctx)
    res = await ctx_tool(ctx, "collect_now")()
    w = res["watching"]
    assert [a["collection"] for a in w["auto"]] == ["Cheap Liquid", "Mid Liquid"]  # most listings first
    assert "budget 1000 STARS" in w["auto"][0]["why"] and "500 listings" in w["auto"][0]["why"]
    assert w["collections"] == ["Plush Pepe", "Durov's Cap", "Cheap Liquid", "Mid Liquid"]
    assert w["budget"] == {"STARS": "1000", "TON": "20"}
    assert "above budget" in w["explicit_notes"]["Durov's Cap"]
    assert "Plush Pepe" not in w["explicit_notes"]

    # cached in the store; health reads the cache without calling Telegram
    assert ctx.store.get(AUTO_KEY)["items"][0]["collection"] == "Cheap Liquid"
    world.gift_types.append(gift(207, "New Cheap", 10, 9999))
    calls = len(world.calls)
    h = await ctx.module.health(ctx)
    assert len(world.calls) == calls
    assert "Cheap Liquid" in h["collector"]["watch_collections"]
    assert "New Cheap" not in (await ctx.module.watch.resolve(ctx.config))["collections"]  # until refresh

    # the background collector snapshots the merged list
    ctx.store.delete(LAST_KEY)
    ctx.store.execute("DELETE FROM {t:listings}")
    await run_job(rt, JOB)
    assert ctx.store.get(LAST_KEY)["collections"] == w["collections"]


async def test_ton_budget_uses_stars_rate():
    budget = per_trade_budget({"max_price": {"TON": 20}, "watch_auto_budget": {"ton": 5}})
    assert budget == {"TON": Decimal(5)}
    assert affordable(Decimal(900), budget, Decimal(200))[0]        # 4.5 TON
    ok, why = affordable(Decimal(5000), budget, Decimal(200))       # 25 TON
    assert not ok and "~25" in why and "above budget 5 TON" in why
    assert not affordable(Decimal(900), budget, None)[0]            # no rate: cannot judge
    assert "no per-trade budget" in affordable(Decimal(1), {}, None)[1]


def test_budget_includes_guard_room():
    from decimal import Decimal
    from earnmod_telegram_nft.collector import per_trade_budget
    b = per_trade_budget({"max_price": {"TON": 20}}, {"TON": Decimal(5)})
    assert b["TON"] == Decimal(5)
