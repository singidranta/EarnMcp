import json
import stat

from earncore.testing import ctx_tool, make_runtime_for_test
from tnft_fakes import SESSION_SECRET, login

from earnmod_telegram_nft.account import extract_init_data


async def test_tools_say_not_logged_in(make_module, tmp_path):
    rt, ctx = make_runtime_for_test(make_module(), tmp_path)
    for name, kw in [("me", {}), ("dialogs", {}), ("my_gifts", {}), ("stars_balance", {}),
                     ("read_messages", {"chat": "giftnews"}), ("buy_gift", {"slug": "PlushPepe-1"})]:
        res = await ctx_tool(ctx, name)(**kw)
        assert "telegram_nft_login_start" in res["error"], (name, res)
    health = (await rt.status())["modules"]["telegram_nft"]["health"]
    assert health["ok"] is False and health["telegram"]["logged_in"] is False


async def test_login_flow_with_2fa_session_private_and_reconnect(make_module, world, tmp_path):
    rt, ctx = make_runtime_for_test(make_module(), tmp_path)
    r = await ctx_tool(ctx, "login_start")(phone="+10000000000")
    assert r["status"] == "code_sent"
    assert (await ctx_tool(ctx, "login_code")(code="00000"))["error"].startswith("PhoneCodeInvalid")
    assert (await ctx_tool(ctx, "login_code")(code="12345"))["status"] == "password_needed"
    assert (await ctx_tool(ctx, "login_password")(password="bad")) == {"error": "wrong 2FA password"}
    r = await ctx_tool(ctx, "login_password")(password="pw")
    assert r["status"] == "logged_in" and r["me"]["username"] == "me_user"
    assert SESSION_SECRET not in json.dumps(r)

    sess = ctx.data_dir / "telegram.session"
    assert sess.read_text() == SESSION_SECRET
    assert stat.S_IMODE(sess.stat().st_mode) == 0o600
    status = await rt.status()
    assert status["modules"]["telegram_nft"]["health"]["ok"] is True
    assert SESSION_SECRET not in json.dumps(status, default=str)
    # Telegram resale commission read from app config (80% to the seller -> 20%, TON 90% -> 10%)
    assert ctx.module.fees.get("telegram")["sell_pct"] == 20

    # a fresh process reconnects from the stored session in start()
    rt2, ctx2 = make_runtime_for_test(make_module(), tmp_path)
    await ctx2.module.start(ctx2)
    assert (await ctx_tool(ctx2, "me")())["id"] == 42

    assert (await ctx_tool(ctx2, "logout")())["status"] == "logged_out"
    assert not sess.exists()
    rt3, ctx3 = make_runtime_for_test(make_module(), tmp_path)
    await ctx3.module.start(ctx3)
    assert "error" in await ctx_tool(ctx3, "me")()


async def test_account_tools(make_module, world, tmp_path):
    rt, ctx = make_runtime_for_test(make_module(), tmp_path)
    await login(ctx)
    d = await ctx_tool(ctx, "dialogs")()
    assert d[0]["name"] == "Gift News" and d[0]["type"] == "channel" and d[0]["unread"] == 3
    ms = await ctx_tool(ctx, "read_messages")(chat="@giftnews", search="floor")
    assert [m["text"] for m in ms] == ["Plush Pepe floor down"]
    sent = await ctx_tool(ctx, "send_message")(chat="giftnews", text="hi")
    assert sent["sent"] and sent["message"]["text"] == "hi"
    assert (await ctx_tool(ctx, "search_channels")(query="gift"))[0]["username"] == "giftnews"
    assert (await ctx_tool(ctx, "join_channel")(target="@giftnews"))["joined"]
    assert (await ctx_tool(ctx, "resolve")(target="friend"))["type"] == "user"
    assert "error" in await ctx_tool(ctx, "resolve")(target="nobody_here")


async def test_flood_wait_short_sleeps_long_returns_wait(make_module, world, tmp_path):
    mod = make_module()
    rt, ctx = make_runtime_for_test(mod, tmp_path)
    await login(ctx)
    world.flood = [5]
    ms = await ctx_tool(ctx, "read_messages")(chat="giftnews")
    assert len(ms) == 2 and mod.sleeps == [6]
    world.flood = [3600]
    res = await ctx_tool(ctx, "read_messages")(chat="giftnews")
    assert res["error"] == "flood_wait" and res["retry_after_s"] == 3600
    world.flood = [3600]  # raw TL calls too
    res = await ctx_tool(ctx, "gift_collections")()
    assert res["retry_after_s"] == 3600


def test_extract_init_data():
    url = ("https://x.app/#tgWebAppData=query_id%3DAAH%26user%3D%257B%2522id%2522%253A42%257D%26hash%3Dabc"
           "&tgWebAppVersion=8.0&tgWebAppPlatform=android")
    assert extract_init_data(url) == "query_id=AAH&user=%7B%22id%22%3A42%7D&hash=abc"
