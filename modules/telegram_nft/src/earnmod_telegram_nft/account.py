"""Telegram userbot (Telethon): login flow, persistent session, flood-wait handling and
plain account tools (dialogs, messages, search, join, resolve).

The Telethon client is created by an injectable `client_factory(session_string)` so tests
use a fake client and never touch the network.
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, unquote, urlparse

from telethon import errors
from telethon import utils as tl_utils
from telethon.tl import functions, types

from earnmod_telegram_nft.util import FloodWait, NotLoggedIn, log

ClientFactory = Callable[[str | None], Any]
SESSION_FILE = "telegram.session"


def telethon_factory(api_id: Callable[[], str], api_hash: Callable[[], str]) -> ClientFactory:
    """Real factory: a TelegramClient on a StringSession (the string is stored by us, chmod 600)."""

    def make(session: str | None) -> Any:
        from telethon import TelegramClient
        from telethon.sessions import StringSession

        return TelegramClient(StringSession(session or ""), int(api_id()), api_hash(),
                              device_model="EarnMcp", app_version="0.1", flood_sleep_threshold=0)

    return make


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, text.encode())
    finally:
        os.close(fd)
    os.chmod(path, 0o600)


def _entity_summary(e: Any) -> dict[str, Any]:
    if e is None:
        return {}
    kind = ("user" if isinstance(e, types.User) else
            "channel" if isinstance(e, types.Channel) and getattr(e, "broadcast", False) else
            "group" if isinstance(e, (types.Chat, types.Channel)) else type(e).__name__)
    name = getattr(e, "title", None) or " ".join(
        p for p in (getattr(e, "first_name", None), getattr(e, "last_name", None)) if p)
    out = {"id": getattr(e, "id", None), "type": kind, "name": name or None,
           "username": getattr(e, "username", None)}
    if kind == "user":
        out["bot"] = bool(getattr(e, "bot", False))
    if getattr(e, "participants_count", None) is not None:
        out["members"] = e.participants_count
    return out


def _message_summary(m: Any) -> dict[str, Any]:
    return {
        "id": m.id,
        "date": m.date.isoformat() if getattr(m, "date", None) else None,
        "chat_id": getattr(m, "chat_id", None),
        "sender_id": getattr(m, "sender_id", None),
        "out": bool(getattr(m, "out", False)),
        "text": getattr(m, "message", None) or getattr(m, "text", None) or "",
        "reply_to": getattr(getattr(m, "reply_to", None), "reply_to_msg_id", None),
        "media": type(m.media).__name__ if getattr(m, "media", None) else None,
    }


class TelegramAccount:
    def __init__(self, data_dir: Path, client_factory: ClientFactory,
                 flood_sleep_max: int = 30, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep):
        self.session_path = Path(data_dir) / SESSION_FILE
        self._factory = client_factory
        self.flood_sleep_max = flood_sleep_max
        self._sleep = sleep
        self.client: Any = None  # authorized, connected client
        self._pending: dict[str, Any] | None = None  # login in progress
        self.me_info: dict[str, Any] | None = None
        self.last_error: str | None = None
        self._webapp_cache: dict[str, tuple[float, str]] = {}

    # session --------------------------------------------------------------
    @property
    def logged_in(self) -> bool:
        return self.client is not None

    def has_session(self) -> bool:
        return self.session_path.exists() and self.session_path.stat().st_size > 0

    def _save_session(self, client: Any) -> None:
        _write_private(self.session_path, client.session.save())

    async def connect_existing(self) -> bool:
        """Reconnect with the stored session. Returns True if authorized."""
        if self.client is not None:
            return True
        if not self.has_session():
            return False
        client = self._factory(self.session_path.read_text().strip())
        await client.connect()
        if not await client.is_user_authorized():
            await client.disconnect()
            self.last_error = "stored session is no longer authorized; log in again"
            return False
        self.client = client
        await self._load_me()
        return True

    async def _load_me(self) -> None:
        me = await self.client.get_me()
        self.me_info = {"id": me.id, "username": me.username, "first_name": me.first_name,
                        "premium": bool(getattr(me, "premium", False))}

    async def disconnect(self) -> None:
        for c in (self.client, (self._pending or {}).get("client")):
            if c is not None:
                try:
                    await c.disconnect()
                except Exception:  # noqa: BLE001
                    log.debug("disconnect failed", exc_info=True)

    # login flow -----------------------------------------------------------
    async def login_start(self, phone: str) -> dict[str, Any]:
        if self.client is not None:
            return {"status": "already_logged_in", "me": self.me_info}
        if self._pending is not None:
            await self._pending["client"].disconnect()
        client = self._factory(None)
        await client.connect()
        sent = await self._call(lambda: client.send_code_request(phone))
        self._pending = {"client": client, "phone": phone, "hash": sent.phone_code_hash}
        return {"status": "code_sent", "delivery": type(getattr(sent, "type", None)).__name__,
                "next": "call telegram_nft_login_code(code) with the code Telegram sent you"}

    async def login_code(self, code: str) -> dict[str, Any]:
        p = self._pending
        if p is None:
            return {"error": "no login in progress, call telegram_nft_login_start(phone) first"}
        try:
            await self._call(lambda: p["client"].sign_in(phone=p["phone"], code=str(code).strip(),
                                                         phone_code_hash=p["hash"]))
        except errors.SessionPasswordNeededError:
            return {"status": "password_needed",
                    "next": "two-step verification is on: call telegram_nft_login_password(password)"}
        except (errors.PhoneCodeInvalidError, errors.PhoneCodeExpiredError) as e:
            return {"error": f"{type(e).__name__}: request a new code with login_start if expired"}
        return await self._finish_login()

    async def login_password(self, password: str) -> dict[str, Any]:
        p = self._pending
        if p is None:
            return {"error": "no login in progress, call telegram_nft_login_start(phone) first"}
        try:
            await self._call(lambda: p["client"].sign_in(password=password))
        except errors.PasswordHashInvalidError:
            return {"error": "wrong 2FA password"}
        return await self._finish_login()

    async def _finish_login(self) -> dict[str, Any]:
        assert self._pending is not None
        client = self._pending["client"]
        self._pending = None
        self._save_session(client)
        self.client = client
        self.last_error = None
        await self._load_me()
        return {"status": "logged_in", "me": self.me_info}

    async def logout(self) -> dict[str, Any]:
        if self.client is not None:
            try:
                await self.client.log_out()
            except Exception:  # noqa: BLE001
                log.warning("log_out failed; removing local session anyway")
        self.client, self.me_info = None, None
        if self.session_path.exists():
            self.session_path.unlink()
        self._webapp_cache.clear()
        return {"status": "logged_out"}

    # calling with flood-wait handling --------------------------------------
    def require(self) -> Any:
        if self.client is None:
            raise NotLoggedIn()
        return self.client

    async def _call(self, make: Callable[[], Awaitable[Any]]) -> Any:
        for attempt in range(2):
            try:
                return await make()
            except errors.FloodWaitError as e:
                secs = int(getattr(e, "seconds", 0) or 0)
                if attempt == 0 and secs <= self.flood_sleep_max:
                    log.info("flood wait %ss, sleeping", secs)
                    await self._sleep(secs + 1)
                    continue
                raise FloodWait(secs) from e
        raise AssertionError("unreachable")

    async def invoke(self, request: Any) -> Any:
        """Raw MTProto request through the logged-in client."""
        client = self.require()
        return await self._call(lambda: client(request))

    async def entity(self, target: str | int) -> Any:
        client = self.require()
        if isinstance(target, str) and target.lstrip("-").isdigit():
            target = int(target)
        return await self._call(lambda: client.get_entity(target))

    async def input_peer(self, target: str | int) -> Any:
        client = self.require()
        if isinstance(target, str) and target.lstrip("-").isdigit():
            target = int(target)
        return await self._call(lambda: client.get_input_entity(target))

    # account tools ---------------------------------------------------------
    async def dialogs(self, limit: int = 30) -> list[dict[str, Any]]:
        client = self.require()
        ds = await self._call(lambda: client.get_dialogs(limit=limit))
        out = []
        for d in ds:
            s = _entity_summary(d.entity)
            s.update({"id": d.id, "name": d.name, "unread": d.unread_count,
                      "last_message": (getattr(d.message, "message", "") or "")[:200]
                      if getattr(d, "message", None) else None})
            out.append(s)
        return out

    async def messages(self, chat: str | int, limit: int = 20, search: str | None = None,
                       offset_id: int = 0) -> list[dict[str, Any]]:
        client = self.require()
        ent = await self.entity(chat)
        ms = await self._call(lambda: client.get_messages(ent, limit=limit, search=search,
                                                          offset_id=offset_id))
        return [_message_summary(m) for m in ms]

    async def send(self, chat: str | int, text: str, reply_to: int | None = None) -> dict[str, Any]:
        client = self.require()
        ent = await self.entity(chat)
        m = await self._call(lambda: client.send_message(ent, text, reply_to=reply_to))
        return {"sent": True, "message": _message_summary(m)}

    async def search_messages(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        """Global search over all chats the account can see."""
        client = self.require()
        ms = await self._call(lambda: client.get_messages(None, search=query, limit=limit))
        return [_message_summary(m) for m in ms]

    async def search_public(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        res = await self.invoke(functions.contacts.SearchRequest(q=query, limit=limit))
        return [_entity_summary(c) for c in list(res.chats) + list(res.users)]

    async def join(self, target: str) -> dict[str, Any]:
        t = target.strip()
        for prefix in ("https://t.me/+", "t.me/+", "https://t.me/joinchat/", "t.me/joinchat/"):
            if t.startswith(prefix):
                res = await self.invoke(functions.messages.ImportChatInviteRequest(t[len(prefix):]))
                chats = getattr(res, "chats", [])
                return {"joined": True, "chat": _entity_summary(chats[0]) if chats else None}
        ent = await self.entity(t)
        await self.invoke(functions.channels.JoinChannelRequest(ent))
        return {"joined": True, "chat": _entity_summary(ent)}

    async def resolve(self, target: str) -> dict[str, Any]:
        return _entity_summary(await self.entity(target))

    # Telegram Mini App auth (initData) -------------------------------------
    async def webapp_init_data(self, bot: str, short_name: str | None = None,
                               url: str | None = None, max_age_s: int = 1800) -> str:
        """initData string for a Mini App, as the app itself would receive it. Cached for
        `max_age_s`. Used by market adapters; never returned from tools (it is a credential)."""
        key = f"{bot}/{short_name or url}"
        hit = self._webapp_cache.get(key)
        if hit and time.time() - hit[0] < max_age_s:
            return hit[1]
        peer = await self.input_peer(bot)
        if short_name:
            app = types.InputBotAppShortName(bot_id=tl_utils.get_input_user(peer),
                                             short_name=short_name)
            res = await self.invoke(functions.messages.RequestAppWebViewRequest(
                peer=peer, app=app, platform="android"))
        else:
            res = await self.invoke(functions.messages.RequestWebViewRequest(
                peer=peer, bot=tl_utils.get_input_user(peer), platform="android", url=url, from_bot_menu=False))
        init = extract_init_data(res.url)
        self._webapp_cache[key] = (time.time(), init)
        return init

    def drop_webapp_cache(self, bot: str | None = None) -> None:
        for k in [k for k in self._webapp_cache if bot is None or k.startswith(f"{bot}/")]:
            del self._webapp_cache[k]


def extract_init_data(url: str) -> str:
    """The `tgWebAppData` value from a web view URL fragment (or query), URL-decoded once."""
    parsed = urlparse(url)
    for part in (parsed.fragment, parsed.query):
        if "tgWebAppData=" in part:
            raw = part.split("tgWebAppData=", 1)[1].split("&tgWebApp", 1)[0]
            return unquote(raw)
    qs = parse_qs(parsed.fragment or parsed.query)
    if "tgWebAppData" in qs:
        return qs["tgWebAppData"][0]
    raise ValueError("web view URL has no tgWebAppData")
