"""TON wallet (tonutils, W5R1 from a mnemonic) and a signer for TON-Connect-style
transactions ({to, amount(nano), payload(base64 BOC), stateInit(base64 BOC)}) such as the ones
the Getgems public API returns for buy / list / cancel.

`send()` is only called from money-action handlers.
"""

from __future__ import annotations

import base64
from decimal import Decimal
from typing import Any, Callable

from earnmod_telegram_nft.util import MarketError, fmt, nano_to_ton

SEND_MODE = 3  # pay fees separately + ignore errors (TON Connect default)
MAX_MESSAGES = 4


def _cell(b64: str | None) -> Any:
    from ton_core import Cell

    if not b64:
        return None
    raw = base64.b64decode(b64 + "=" * (-len(b64) % 4)) if not _is_hex(b64) else bytes.fromhex(b64)
    return Cell.one_from_boc(raw)


def _is_hex(s: str) -> bool:
    return len(s) % 2 == 0 and all(c in "0123456789abcdefABCDEF" for c in s)


def build_wallet_messages(messages: list[dict[str, Any]]) -> list[Any]:
    """TON Connect messages -> tonutils WalletMessages (pure, no network)."""
    from ton_core import Address, StateInit, WalletMessage
    from tonutils.contracts.wallet import InternalMessage

    out = []
    for m in messages:
        si = _cell(m.get("stateInit"))
        out.append(WalletMessage(send_mode=SEND_MODE, message=InternalMessage(
            dest=Address(m["to"]), value=int(m["amount"]), body=_cell(m.get("payload")),
            state_init=StateInit.deserialize(si.begin_parse()) if si is not None else None)))
    return out


def tx_total_nano(messages: list[dict[str, Any]]) -> int:
    return sum(int(m["amount"]) for m in messages)


def same_address(a: str, b: str) -> bool:
    from ton_core import Address

    try:
        return Address(a).to_str(False) == Address(b).to_str(False)
    except Exception:  # noqa: BLE001
        return a == b


class TonWalletService:
    """Lazily builds the wallet; holds the private key in memory only."""

    def __init__(self, mnemonic: Callable[[], str | None], testnet: bool = False,
                 api_key: Callable[[], str | None] | None = None, version: str = "v5r1"):
        self._mnemonic = mnemonic
        self.testnet = testnet
        self._api_key = api_key or (lambda: None)
        self.version = version.lower()
        self._client: Any = None
        self._wallet: Any = None

    def configured(self) -> bool:
        return bool(self._mnemonic())

    def _cls(self) -> Any:
        from tonutils.contracts.wallet import WalletV4R2, WalletV5R1

        return {"v5r1": WalletV5R1, "w5": WalletV5R1, "v4r2": WalletV4R2}[self.version]

    def _build(self) -> Any:
        if self._wallet is None:
            from ton_core import NetworkGlobalID
            from tonutils.clients import ToncenterClient

            m = self._mnemonic()
            if not m:
                raise MarketError("TON wallet not configured: set TELEGRAM_NFT_TON_MNEMONIC in .env")
            net = NetworkGlobalID.TESTNET if self.testnet else NetworkGlobalID.MAINNET
            self._client = ToncenterClient(net, api_key=self._api_key())
            self._wallet, _, _, _ = self._cls().from_mnemonic(self._client, m.split())
        return self._wallet

    def address(self) -> str:
        return self._build().address.to_str(is_bounceable=False, is_test_only=self.testnet)

    async def _connected(self) -> Any:
        w = self._build()
        if not self._client.connected:
            await self._client.connect()
        return w

    async def balance(self) -> Decimal:
        w = await self._connected()
        await w.refresh()
        return nano_to_ton(w.balance)

    async def send(self, messages: list[dict[str, Any]], max_total: Decimal,
                   expected_from: str | None = None) -> dict[str, Any]:
        if not messages or len(messages) > MAX_MESSAGES:
            raise MarketError(f"refusing a transaction with {len(messages)} messages")
        if expected_from and not same_address(expected_from, self.address()):
            raise MarketError("transaction was prepared for another wallet")
        total = nano_to_ton(tx_total_nano(messages))
        if total > max_total:
            raise MarketError(f"transaction sends {fmt(total)} TON > allowed {fmt(max_total)} TON")
        w = await self._connected()
        ext = await w.batch_transfer_message(build_wallet_messages(messages))
        return {"tx_hash": getattr(ext, "normalized_hash", None), "sent_ton": total}

    async def close(self) -> None:
        if self._client is not None and self._client.connected:
            await self._client.close()
