"""User notifications and approval channels.

A channel delivers text (and optional approve/reject buttons) to the user.
Built in: log (stderr) and Telegram bot (Bot API, inline buttons, long-poll for presses).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable, Protocol

import httpx

log = logging.getLogger("earnmcp.notify")

DecisionCallback = Callable[[str, bool], Awaitable[str]]  # (approval_id, approve?) -> reply text


class Channel(Protocol):
    name: str

    async def send(self, text: str, approval_id: str | None = None) -> None: ...


class LogChannel:
    name = "log"

    async def send(self, text: str, approval_id: str | None = None) -> None:
        suffix = f" [approval {approval_id}: earn_approve / earn_reject]" if approval_id else ""
        log.warning("%s%s", text, suffix)


class TelegramBotChannel:
    """Sends to one chat via a bot; accepts button presses only from that chat."""

    name = "telegram_bot"

    def __init__(self, token: str, chat_id: str | int):
        self._base = f"https://api.telegram.org/bot{token}"
        self.chat_id = str(chat_id)
        self._client = httpx.AsyncClient(timeout=40)
        self._offset = 0

    async def send(self, text: str, approval_id: str | None = None) -> None:
        payload: dict = {"chat_id": self.chat_id, "text": text[:4000]}
        if approval_id:
            payload["reply_markup"] = {"inline_keyboard": [[
                {"text": "✅ Approve", "callback_data": f"ok:{approval_id}"},
                {"text": "❌ Reject", "callback_data": f"no:{approval_id}"},
            ]]}
        try:
            r = await self._client.post(f"{self._base}/sendMessage", json=payload)
            r.raise_for_status()
        except httpx.HTTPError as e:  # never leak the token: log only the error type/status
            log.error("telegram bot send failed: %s", type(e).__name__)

    async def poll(self, on_decision: DecisionCallback, on_command: Callable[[str], Awaitable[str]]) -> None:
        while True:
            try:
                r = await self._client.get(f"{self._base}/getUpdates", params={
                    "offset": self._offset, "timeout": 30,
                    "allowed_updates": '["callback_query","message"]'})
                r.raise_for_status()
                for upd in r.json().get("result", []):
                    self._offset = upd["update_id"] + 1
                    await self._handle(upd, on_decision, on_command)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - keep polling
                log.error("telegram bot poll error: %s", type(e).__name__)
                await asyncio.sleep(5)

    async def _handle(self, upd: dict, on_decision: DecisionCallback,
                      on_command: Callable[[str], Awaitable[str]]) -> None:
        cq = upd.get("callback_query")
        if cq:
            if str(cq.get("message", {}).get("chat", {}).get("id")) != self.chat_id:
                return
            kind, _, aid = cq.get("data", "").partition(":")
            reply = await on_decision(aid, kind == "ok")
            await self._client.post(f"{self._base}/answerCallbackQuery",
                                    json={"callback_query_id": cq["id"], "text": reply[:190]})
            await self.send(reply)
            return
        msg = upd.get("message")
        if msg and str(msg.get("chat", {}).get("id")) == self.chat_id:
            text = (msg.get("text") or "").strip()
            if text.startswith("/"):
                await self.send(await on_command(text))


class Notifier:
    def __init__(self, channels: list[Channel] | None = None):
        self.channels: list[Channel] = channels or [LogChannel()]

    async def send(self, text: str, approval_id: str | None = None) -> None:
        for ch in self.channels:
            try:
                await ch.send(text, approval_id)
            except Exception as e:  # noqa: BLE001
                log.error("channel %s failed: %s", ch.name, type(e).__name__)

    def bot(self) -> TelegramBotChannel | None:
        return next((c for c in self.channels if isinstance(c, TelegramBotChannel)), None)
