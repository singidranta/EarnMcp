"""Orders, paper portfolio and ledger bookkeeping for spot trading.

Two books share one `orders` table: `paper` (filled by `paper_*` against live order books,
used by the money actions' simulate handlers) and `live` (real exchange orders, placed only
from the real handlers). Ledger rules (what the money actions return):

- buy that is done at placement (market/IOC, or a limit filled at once):
    -cost (trade) and -fee (fee), actual amounts;
- buy that rests on the book (GTC): the whole commitment is booked at placement
    (-amount*limit trade, -estimated taker fee) and trued up by `settle_order` / `cancel_order`
    when the order is closed (refund of the unused part);
- sell: +proceeds (trade) and -fee (fee) for each newly filled part.
"""

from __future__ import annotations

import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from earncore import ActionResult, LedgerEntry

from earnmod_markets import book as bk
from earnmod_markets.exchanges import ExchangeHub, split_symbol

TERMINAL = {"closed", "canceled", "expired", "rejected"}
ZERO = Decimal(0)
DUST = Decimal("1e-12")


def D(x: Any) -> Decimal:
    if x is None or x == "":
        return ZERO
    return x if isinstance(x, Decimal) else Decimal(str(x))


def fmt(x: Decimal) -> str:
    return f"{x.normalize():f}" if x != 0 else "0"


SCHEMA = """
CREATE TABLE IF NOT EXISTS {t:paper_balances} (
    account TEXT NOT NULL, asset TEXT NOT NULL, free TEXT NOT NULL DEFAULT '0',
    locked TEXT NOT NULL DEFAULT '0', PRIMARY KEY (account, asset));
CREATE TABLE IF NOT EXISTS {t:orders} (
    id TEXT PRIMARY KEY, book TEXT NOT NULL, exchange TEXT NOT NULL, symbol TEXT NOT NULL,
    side TEXT NOT NULL, type TEXT NOT NULL, tif TEXT NOT NULL,
    amount TEXT NOT NULL, price TEXT, filled TEXT NOT NULL DEFAULT '0',
    cost TEXT NOT NULL DEFAULT '0', fee TEXT NOT NULL DEFAULT '0', fee_currency TEXT,
    status TEXT NOT NULL, reserved TEXT NOT NULL DEFAULT '0', reserved_fee TEXT NOT NULL DEFAULT '0',
    locked TEXT NOT NULL DEFAULT '0',
    booked_cost TEXT NOT NULL DEFAULT '0', booked_fee TEXT NOT NULL DEFAULT '0',
    exchange_order_id TEXT, settle_requested TEXT,
    created TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')), updated TEXT, note TEXT);
CREATE INDEX IF NOT EXISTS {t:orders_status} ON {t:orders}(book, status);
CREATE TABLE IF NOT EXISTS {t:fills} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    order_id TEXT, book TEXT, exchange TEXT, symbol TEXT, side TEXT,
    amount TEXT, price TEXT, fee TEXT, fee_currency TEXT);
CREATE TABLE IF NOT EXISTS {t:cost_basis} (
    book TEXT NOT NULL, exchange TEXT NOT NULL, asset TEXT NOT NULL, quote TEXT NOT NULL,
    qty TEXT NOT NULL DEFAULT '0', cost TEXT NOT NULL DEFAULT '0', realized TEXT NOT NULL DEFAULT '0',
    PRIMARY KEY (book, exchange, asset, quote));
CREATE TABLE IF NOT EXISTS {t:lots} (
    id INTEGER PRIMARY KEY AUTOINCREMENT, book TEXT NOT NULL, exchange TEXT NOT NULL,
    asset TEXT NOT NULL, quote TEXT NOT NULL, ts TEXT NOT NULL, qty TEXT NOT NULL,
    qty_left TEXT NOT NULL, unit_cost TEXT NOT NULL, source TEXT);
CREATE INDEX IF NOT EXISTS {t:lots_pos} ON {t:lots}(book, exchange, asset, quote);
"""

DEC_FIELDS = ("amount", "price", "filled", "cost", "fee", "reserved", "reserved_fee", "locked",
              "booked_cost", "booked_fee")


class OrderError(Exception):
    pass


class Trader:
    def __init__(self, store: Any, hub: ExchangeHub, config: dict[str, Any]):
        self.store = store
        self.hub = hub
        self.cfg = config
        self.store.migrate(SCHEMA)

    # orders table -------------------------------------------------------------
    def get_order(self, oid: str) -> dict[str, Any] | None:
        rows = self.store.query("SELECT * FROM {t:orders} WHERE id=?", (oid,))
        return self._dec(rows[0]) if rows else None

    def orders(self, book: str | None = None, status: str | None = None,
               exchange: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM {t:orders} WHERE 1=1", []
        if book:
            sql += " AND book=?"; args.append(book)
        if status == "open":
            sql += " AND status='open'"
        elif status:
            sql += " AND status=?"; args.append(status)
        if exchange:
            sql += " AND exchange=?"; args.append(exchange)
        sql += " ORDER BY created DESC LIMIT ?"
        args.append(limit)
        return [self._dec(r) for r in self.store.query(sql, tuple(args))]

    @staticmethod
    def _dec(r: dict[str, Any]) -> dict[str, Any]:
        r = dict(r)
        for f in DEC_FIELDS:
            r[f] = D(r.get(f))
        return r

    def _save(self, o: dict[str, Any]) -> None:
        cols = [c for c in o if not c.startswith("_")]
        vals = [fmt(o[c]) if isinstance(o[c], Decimal) else o[c] for c in cols]
        self.store.execute(
            f"INSERT INTO {{t:orders}}({','.join(cols)}) VALUES({','.join('?' * len(cols))})"
            f" ON CONFLICT(id) DO UPDATE SET {','.join(f'{c}=excluded.{c}' for c in cols if c != 'id')}",
            tuple(vals))

    @staticmethod
    def public(o: dict[str, Any]) -> dict[str, Any]:
        keep = ("id", "book", "exchange", "symbol", "side", "type", "tif", "amount", "price", "filled",
                "cost", "fee", "fee_currency", "status", "exchange_order_id", "created", "updated", "note")
        out = {k: (fmt(o[k]) if isinstance(o.get(k), Decimal) else o.get(k)) for k in keep}
        out["avg_price"] = fmt(o["cost"] / o["filled"]) if o["filled"] else None
        return out

    # cost basis ----------------------------------------------------------------
    def _fill(self, o: dict[str, Any], amount: Decimal, price: Decimal, fee: Decimal, fee_ccy: str) -> None:
        if amount <= 0:
            return
        base, quote = split_symbol(o["symbol"])
        self.store.execute(
            "INSERT INTO {t:fills}(order_id,book,exchange,symbol,side,amount,price,fee,fee_currency)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (o["id"], o["book"], o["exchange"], o["symbol"], o["side"], fmt(amount), fmt(price),
             fmt(fee), fee_ccy))
        rows = self.store.query("SELECT * FROM {t:cost_basis} WHERE book=? AND exchange=? AND asset=? AND quote=?",
                                (o["book"], o["exchange"], base, quote))
        qty, cost, realized = (D(rows[0]["qty"]), D(rows[0]["cost"]), D(rows[0]["realized"])) if rows \
            else (ZERO, ZERO, ZERO)
        if fee_ccy in (quote, base):
            fee_q = fee if fee_ccy == quote else fee * price
        else:  # fee paid in a third currency (e.g. BNB): count it at the taker rate, conservatively
            fee_q = amount * price * D(o.get("_taker") or self.default_fee())
        if o["side"] == "buy":
            got = amount - (fee if fee_ccy == base else ZERO)
            add = amount * price + (fee_q if fee_ccy != base else ZERO)
            qty, cost = qty + got, cost + add
            if got > 0:
                self._add_lot(o["book"], o["exchange"], base, quote, got, add / got, o["id"])
        else:
            avg = cost / qty if qty > 0 else ZERO
            sold = min(amount, qty)
            realized += amount * price - fee_q - avg * sold
            qty, cost = qty - sold, cost - avg * sold
            if qty <= DUST:
                qty = cost = ZERO
            self._consume_lots(o["book"], o["exchange"], base, quote, sold)
        self._set_basis(o["book"], o["exchange"], base, quote, qty, cost, realized)

    def default_fee(self) -> Decimal:
        return D(self.cfg.get("default_fee", "0.001"))

    def _set_basis(self, book: str, ex: str, base: str, quote: str, qty: Decimal, cost: Decimal,
                   realized: Decimal) -> None:
        self.store.execute(
            "INSERT INTO {t:cost_basis}(book,exchange,asset,quote,qty,cost,realized) VALUES(?,?,?,?,?,?,?)"
            " ON CONFLICT(book,exchange,asset,quote) DO UPDATE SET qty=excluded.qty, cost=excluded.cost,"
            " realized=excluded.realized",
            (book, ex, base, quote, fmt(qty), fmt(cost), fmt(realized)))

    # lots: only for the age of a position (held_since); the cost basis is the average cost
    def _add_lot(self, book: str, ex: str, base: str, quote: str, qty: Decimal, unit_cost: Decimal,
                 source: str, ts: str | None = None) -> None:
        self.store.execute(
            "INSERT INTO {t:lots}(book,exchange,asset,quote,ts,qty,qty_left,unit_cost,source)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (book, ex, base, quote, ts or _now(), fmt(qty), fmt(qty), fmt(unit_cost), source))

    def _consume_lots(self, book: str, ex: str, base: str, quote: str, qty: Decimal) -> None:
        """FIFO: a sale closes the oldest lots first."""
        for lot in self.store.query(
                "SELECT id, qty_left FROM {t:lots} WHERE book=? AND exchange=? AND asset=? AND quote=?"
                " AND qty_left != '0' ORDER BY ts, id", (book, ex, base, quote)):
            if qty <= 0:
                break
            left = D(lot["qty_left"])
            take = min(left, qty)
            qty -= take
            rest = left - take
            self.store.execute("UPDATE {t:lots} SET qty_left=? WHERE id=?",
                               (fmt(rest) if rest > DUST else "0", lot["id"]))

    def lots(self, book: str, ex: str, base: str, quote: str) -> list[dict[str, Any]]:
        return self.store.query(
            "SELECT ts, qty, qty_left, unit_cost, source FROM {t:lots} WHERE book=? AND exchange=?"
            " AND asset=? AND quote=? AND qty_left != '0' ORDER BY ts, id", (book, ex, base, quote))

    def position(self, book: str, ex: str, symbol: str) -> dict[str, Any] | None:
        """Tracked position from fills made through this module (and imports): qty, total cost
        incl. buy fees, average cost per unit, realized P&L and held_since (oldest open lot)."""
        base, quote = split_symbol(symbol)
        rows = self.store.query("SELECT * FROM {t:cost_basis} WHERE book=? AND exchange=? AND asset=?"
                                " AND quote=?", (book, ex, base, quote))
        if not rows:
            return None
        qty, cost = D(rows[0]["qty"]), D(rows[0]["cost"])
        lots = self.lots(book, ex, base, quote)
        return {"book": book, "exchange": ex, "symbol": f"{base}/{quote}", "asset": base, "quote": quote,
                "qty": qty, "cost": cost, "avg": cost / qty if qty > 0 else ZERO,
                "realized": D(rows[0]["realized"]),
                "opened": parse_ts(lots[0]["ts"]) if lots else None,
                "held_since": parse_ts(lots[-1]["ts"]) if lots else None, "lots": len(lots)}

    def held_since(self, book: str, ex: str, symbol: str, amount: Decimal) -> datetime | None:
        """Age of `amount` for the break-even rule: a sale takes the oldest lots first (FIFO), and is
        only as old as the YOUNGEST lot it needs. So a fresh top-up never inherits an old lot's age."""
        base, quote = split_symbol(symbol)
        lots = self.lots(book, ex, base, quote)
        got = ZERO
        for lot in lots:
            got += D(lot["qty_left"])
            if got + DUST >= amount:
                return parse_ts(lot["ts"])
        return parse_ts(lots[-1]["ts"]) if lots else None

    def import_position(self, book: str, ex: str, symbol: str, qty: Decimal, unit_cost: Decimal,
                        held_since: str | None) -> dict[str, Any]:
        """Record holdings bought outside this module (the user's own figures)."""
        base, quote = split_symbol(symbol)
        pos = self.position(book, ex, symbol)
        q0, c0, r0 = (pos["qty"], pos["cost"], pos["realized"]) if pos else (ZERO, ZERO, ZERO)
        self._add_lot(book, ex, base, quote, qty, unit_cost, "import", held_since)
        self._set_basis(book, ex, base, quote, q0 + qty, c0 + qty * unit_cost, r0)
        return self.position(book, ex, symbol)  # type: ignore[return-value]

    def cost_basis(self, book: str, exchange: str | None = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM {t:cost_basis} WHERE book=?", [book]
        if exchange:
            sql += " AND exchange=?"; args.append(exchange)
        return self.store.query(sql, tuple(args))

    # paper balances ---------------------------------------------------------------
    def ensure_paper(self, account: str) -> None:
        if self.store.query("SELECT 1 FROM {t:paper_balances} WHERE account=? LIMIT 1", (account,)):
            return
        start = self.cfg.get("paper_balances") or {"USDT": 10000}
        for asset, amt in start.items():
            self.store.execute("INSERT INTO {t:paper_balances}(account,asset,free,locked) VALUES(?,?,?,'0')",
                               (account, asset.upper(), fmt(D(amt))))

    def paper_balances(self, account: str) -> dict[str, dict[str, Decimal]]:
        self.ensure_paper(account)
        rows = self.store.query("SELECT * FROM {t:paper_balances} WHERE account=?", (account,))
        return {r["asset"]: {"free": D(r["free"]), "locked": D(r["locked"])} for r in rows}

    def _adj(self, account: str, asset: str, dfree: Decimal = ZERO, dlocked: Decimal = ZERO) -> None:
        bal = self.paper_balances(account).get(asset, {"free": ZERO, "locked": ZERO})
        free, locked = bal["free"] + dfree, bal["locked"] + dlocked
        eps = Decimal("1e-12")
        if free < -eps or locked < -eps:
            raise OrderError(f"paper balance of {asset} would go negative")
        free, locked = max(free, ZERO), max(locked, ZERO)
        self.store.execute(
            "INSERT INTO {t:paper_balances}(account,asset,free,locked) VALUES(?,?,?,?)"
            " ON CONFLICT(account,asset) DO UPDATE SET free=excluded.free, locked=excluded.locked",
            (account, asset, fmt(free), fmt(locked)))

    def paper_reset(self, account: str) -> None:
        self.store.execute("DELETE FROM {t:paper_balances} WHERE account=?", (account,))
        self.store.execute("UPDATE {t:orders} SET status='canceled', locked='0', note='paper reset'"
                           " WHERE book='paper' AND exchange=? AND status='open'", (account,))
        self.store.execute("DELETE FROM {t:cost_basis} WHERE book='paper' AND exchange=?", (account,))
        self.store.execute("DELETE FROM {t:lots} WHERE book='paper' AND exchange=?", (account,))
        self.ensure_paper(account)

    # ledger math ----------------------------------------------------------------------
    @staticmethod
    def needs_settlement(o: dict[str, Any]) -> bool:
        if o["side"] == "buy":
            if o["reserved"] > 0 or o["reserved_fee"] > 0:
                return o["status"] in TERMINAL
            return o["cost"] != o["booked_cost"] or o["fee"] != o["booked_fee"]
        return o["cost"] != o["booked_cost"] or o["fee"] != o["booked_fee"]

    @staticmethod
    def booking(o: dict[str, Any]) -> list[LedgerEntry]:
        """Ledger entries that bring the books in line with the order's current state, and
        mark them booked on `o` (caller saves the order)."""
        base, quote = split_symbol(o["symbol"])
        fee_ccy = o.get("fee_currency") or quote
        ref = o.get("exchange_order_id") or o["id"]
        tag = f"{o['book']} {o['exchange']} {o['side']} {o['symbol']}"
        out: list[LedgerEntry] = []

        def add(amount: Decimal, ccy: str, cat: str, note: str) -> None:
            if amount != 0:
                out.append(LedgerEntry(amount=amount, currency=ccy, category=cat, ref=ref, note=f"{tag}: {note}"))

        if o["side"] == "buy":
            if o["status"] not in TERMINAL and o["reserved"] == 0 and o["booked_cost"] == 0 \
                    and o["booked_fee"] == 0 and o["type"] == "limit" and o["tif"] == "GTC":
                # resting order: book the whole commitment now, true it up when it closes
                res = o["amount"] * o["price"]
                res_fee = res * D(o.get("_taker", "0.001"))
                add(-res, quote, "trade", "reserved for resting buy")
                add(-res_fee, quote, "fee", "estimated taker fee reserved")
                o["reserved"], o["reserved_fee"] = res, res_fee
                return out
            if o["reserved"] > 0 or o["reserved_fee"] > 0:
                if o["status"] not in TERMINAL:
                    return out
                add(o["reserved"] - o["cost"], quote, "refund", "unused reservation returned")
                if fee_ccy == quote:
                    add(o["reserved_fee"] - o["fee"], quote, "refund", "fee reservation trued up")
                else:
                    add(o["reserved_fee"], quote, "refund", "fee reservation returned")
                    add(-o["fee"], fee_ccy, "fee", "exchange fee")
                o["reserved"] = o["reserved_fee"] = ZERO
            else:
                add(-(o["cost"] - o["booked_cost"]), quote, "trade", "bought")
                add(-(o["fee"] - o["booked_fee"]), fee_ccy, "fee", "exchange fee")
        else:
            add(o["cost"] - o["booked_cost"], quote, "trade", "sold")
            add(-(o["fee"] - o["booked_fee"]), fee_ccy, "fee", "exchange fee")
        o["booked_cost"], o["booked_fee"] = o["cost"], o["fee"]
        return out

    # paper execution --------------------------------------------------------------------
    async def paper_place(self, p: dict[str, Any]) -> ActionResult:
        ex, symbol, side = p["exchange"], p["symbol"], p["side"]
        base, quote = split_symbol(symbol)
        amount = D(p["amount"])
        limit = D(p["limit_price"]) if p.get("limit_price") is not None else None
        taker = D(await self.hub.fee(ex, symbol, "taker"))
        ob = await self.hub.call(ex, "fetch_order_book", symbol, 100)
        levels = ob["asks"] if side == "buy" else ob["bids"]
        w = bk.walk(levels, amount=float(amount), limit_price=float(limit) if limit else None, side=side)
        filled = amount if w.complete else D(w.filled).quantize(Decimal("1e-12"))
        cost = D(w.cost).quantize(Decimal("1e-10"))
        fee = cost * taker
        rest = amount - filled if p["tif"] == "GTC" else ZERO
        if rest < 0:
            rest = ZERO
        bals = self.paper_balances(ex)
        try:
            if side == "buy":
                need = cost + fee + rest * (limit or ZERO) * (1 + taker)
                have = bals.get(quote, {}).get("free", ZERO)
                if need > have:
                    raise OrderError(f"insufficient paper {quote}: need {fmt(need)}, free {fmt(have)}")
            else:
                have = bals.get(base, {}).get("free", ZERO)
                if amount > have:
                    raise OrderError(f"cannot sell {fmt(amount)} {base}: paper holds {fmt(have)} free")
        except OrderError as e:
            return ActionResult(ok=False, error=str(e))
        if filled == 0 and rest == 0:
            return ActionResult(ok=False, error="nothing fillable at that price (IOC); order not placed")
        o = self._new_order(p, "paper", ex)
        o["filled"], o["cost"], o["fee"], o["fee_currency"] = filled, cost, fee, quote
        o["_taker"] = taker
        if side == "buy":
            self._adj(ex, quote, dfree=-(cost + fee))
            self._adj(ex, base, dfree=filled)
            if rest > 0:
                lock = rest * limit * (1 + taker)
                self._adj(ex, quote, dfree=-lock, dlocked=lock)
                o["locked"] = lock
        else:
            self._adj(ex, base, dfree=-filled)
            self._adj(ex, quote, dfree=cost - fee)
            if rest > 0:
                self._adj(ex, base, dfree=-rest, dlocked=rest)
                o["locked"] = rest
        o["status"] = "open" if rest > 0 else ("closed" if filled >= amount else "canceled")
        self._fill(o, filled, cost / filled if filled else ZERO, fee, quote)
        ledger = self.booking(o)
        o.pop("_taker", None)
        o["updated"] = _now()
        self._save(o)
        return ActionResult(data={"order": self.public(o), "book": "paper",
                                  "fill": w.as_dict(), "note": _fill_note(o)}, ledger=ledger)

    async def paper_cancel(self, p: dict[str, Any]) -> ActionResult:
        o = self.get_order(p["order_id"])
        if o is None or o["book"] != "paper":
            return ActionResult(ok=False, error="no such paper order")
        if o["status"] != "open":
            return ActionResult(ok=False, error=f"order is {o['status']}")
        self._unlock(o)
        o["status"], o["updated"] = "canceled", _now()
        ledger = self.booking(o)
        self._save(o)
        return ActionResult(data={"order": self.public(o), "book": "paper"}, ledger=ledger)

    def _unlock(self, o: dict[str, Any]) -> None:
        base, quote = split_symbol(o["symbol"])
        if o["locked"] > 0:
            asset = quote if o["side"] == "buy" else base
            self._adj(o["exchange"], asset, dfree=o["locked"], dlocked=-o["locked"])
            o["locked"] = ZERO

    async def paper_match(self) -> list[str]:
        """Fill resting paper orders whose limit the market has reached (whole remaining size at
        the limit price, maker fee; queue position is ignored). Returns ids needing settlement."""
        changed = []
        for o in self.orders(book="paper", status="open", limit=500):
            try:
                t = await self.hub.call(o["exchange"], "fetch_ticker", o["symbol"])
            except Exception:  # noqa: BLE001
                continue
            bid, ask = t.get("bid"), t.get("ask")
            L = o["price"]
            hit = (o["side"] == "buy" and ask is not None and D(ask) <= L) or \
                  (o["side"] == "sell" and bid is not None and D(bid) >= L)
            if not hit:
                continue
            base, quote = split_symbol(o["symbol"])
            rest = o["amount"] - o["filled"]
            maker = D(await self.hub.fee(o["exchange"], o["symbol"], "maker"))
            cost, fee = rest * L, rest * L * maker
            locked = o["locked"]
            o["locked"] = ZERO
            if o["side"] == "buy":
                self._adj(o["exchange"], quote, dlocked=-locked, dfree=locked - cost - fee)
                self._adj(o["exchange"], base, dfree=rest)
            else:
                self._adj(o["exchange"], base, dlocked=-locked)
                self._adj(o["exchange"], quote, dfree=cost - fee)
            o["filled"], o["cost"], o["fee"] = o["amount"], o["cost"] + cost, o["fee"] + fee
            o["status"], o["updated"] = "closed", _now()
            self._fill(o, rest, L, fee, quote)
            self._save(o)
            if self.needs_settlement(o):
                changed.append(o["id"])
        return changed

    def settle_from_row(self, oid: str) -> ActionResult:
        o = self.get_order(oid)
        if o is None:
            return ActionResult(ok=False, error="no such order")
        ledger = self.booking(o)
        o["settle_requested"] = None
        self._save(o)
        return ActionResult(data={"order": self.public(o), "booked": len(ledger)}, ledger=ledger)

    # live execution --------------------------------------------------------------------------
    async def live_place(self, p: dict[str, Any]) -> ActionResult:
        ex, symbol, side = p["exchange"], p["symbol"], p["side"]
        base, quote = split_symbol(symbol)
        client = self.hub.private(ex)
        await self.hub.ensure_markets(client)
        amount = D(p["amount"])
        if side == "sell":
            bal = await self.hub.call(ex, "fetch_balance", private=True)
            free = D((bal.get(base) or {}).get("free"))
            if free < amount:
                return ActionResult(ok=False, error=f"cannot sell {fmt(amount)} {base}: exchange free balance {fmt(free)}")
        price = p.get("limit_price")
        amt_s = client.amount_to_precision(symbol, float(amount))
        px_s = client.price_to_precision(symbol, float(price))
        params = {"timeInForce": p["tif"]}
        # market orders are sent as limit IOC at the protected price: the cost cap holds.
        res = await self.hub.call(ex, "create_order", symbol, "limit", side, float(amt_s), float(px_s),
                                  params, private=True)
        o = self._new_order(p, "live", ex)
        o["amount"], o["price"] = D(amt_s), D(px_s)
        o["exchange_order_id"] = str(res.get("id"))
        o["_taker"] = D(await self.hub.fee(ex, symbol, "taker"))
        if res.get("status") is None or (p["tif"] == "IOC" and res.get("status") == "open"):
            try:
                res = await self.hub.call(ex, "fetch_order", o["exchange_order_id"], symbol, private=True)
            except Exception as e:  # noqa: BLE001
                o["note"] = f"fetch_order failed after create: {type(e).__name__}"
        self._apply_exchange_state(o, res)
        ledger = self.booking(o)
        o.pop("_taker", None)
        self._save(o)
        return ActionResult(data={"order": self.public(o), "book": "live", "note": _fill_note(o)},
                            ledger=ledger)

    def _apply_exchange_state(self, o: dict[str, Any], res: dict[str, Any]) -> None:
        base, quote = split_symbol(o["symbol"])
        prev_filled, prev_cost, prev_fee = o["filled"], o["cost"], o["fee"]
        filled = D(res.get("filled"))
        cost = D(res.get("cost")) if res.get("cost") is not None else filled * D(res.get("average") or o["price"])
        fee, ccy = _fee_of(res)
        if fee is None:  # exchange did not report it: conservative estimate at taker rate
            fee, ccy = cost * D(o.get("_taker") or "0.001"), quote
            o["note"] = (o.get("note") or "") + " fee estimated"
        o["filled"], o["cost"], o["fee"], o["fee_currency"] = filled, cost, fee, ccy or quote
        st = res.get("status") or "open"
        o["status"] = st if st in TERMINAL or st == "open" else "open"
        o["updated"] = _now()
        if filled > prev_filled:
            d_amt = filled - prev_filled
            self._fill(o, d_amt, (cost - prev_cost) / d_amt, fee - prev_fee, o["fee_currency"])

    async def live_cancel(self, p: dict[str, Any]) -> ActionResult:
        o = self.get_order(p["order_id"])
        if o is None or o["book"] != "live":
            return ActionResult(ok=False, error="no such live order")
        if o["status"] != "open":
            return ActionResult(ok=False, error=f"order is {o['status']}")
        await self.hub.call(o["exchange"], "cancel_order", o["exchange_order_id"], o["symbol"], private=True)
        res = await self.hub.call(o["exchange"], "fetch_order", o["exchange_order_id"], o["symbol"], private=True)
        self._apply_exchange_state(o, res)
        if o["status"] == "open":
            o["status"] = "canceled"
        ledger = self.booking(o)
        self._save(o)
        return ActionResult(data={"order": self.public(o), "book": "live"}, ledger=ledger)

    async def live_settle(self, p: dict[str, Any]) -> ActionResult:
        o = self.get_order(p["order_id"])
        if o is None or o["book"] != "live":
            return ActionResult(ok=False, error="no such live order")
        if o["status"] == "open":
            res = await self.hub.call(o["exchange"], "fetch_order", o["exchange_order_id"], o["symbol"], private=True)
            self._apply_exchange_state(o, res)
            self._save(o)
        return self.settle_from_row(o["id"])

    async def live_sync(self) -> list[str]:
        """Refresh open live orders from the exchange (read-only). Returns ids needing settlement."""
        out = []
        for o in self.orders(book="live", status="open", limit=200):
            if not self.hub.has_keys(o["exchange"]):
                continue
            try:
                res = await self.hub.call(o["exchange"], "fetch_order", o["exchange_order_id"], o["symbol"],
                                          private=True)
            except Exception:  # noqa: BLE001
                continue
            self._apply_exchange_state(o, res)
            self._save(o)
            if self.needs_settlement(o):
                out.append(o["id"])
        return out

    def mark_settle_requested(self, oid: str, signature: str) -> bool:
        """True if a settlement for this order state was not requested yet (avoids duplicate approvals)."""
        o = self.get_order(oid)
        if o is None or o.get("settle_requested") == signature:
            return False
        self.store.execute("UPDATE {t:orders} SET settle_requested=? WHERE id=?", (signature, oid))
        return True

    # helpers ------------------------------------------------------------------------------------
    @staticmethod
    def _new_order(p: dict[str, Any], book: str, ex: str) -> dict[str, Any]:
        return {"id": p.get("client_id") or uuid.uuid4().hex[:12], "book": book, "exchange": ex,
                "symbol": p["symbol"], "side": p["side"], "type": p["type"], "tif": p["tif"],
                "amount": D(p["amount"]), "price": D(p["limit_price"]) if p.get("limit_price") else ZERO,
                "filled": ZERO, "cost": ZERO, "fee": ZERO, "fee_currency": None, "status": "open",
                "reserved": ZERO, "reserved_fee": ZERO, "locked": ZERO, "booked_cost": ZERO,
                "booked_fee": ZERO, "exchange_order_id": None, "settle_requested": None,
                "created": _now(), "updated": _now(), "note": p.get("note")}


def _fee_of(res: dict[str, Any]) -> tuple[Decimal | None, str | None]:
    fees = res.get("fees") or ([res["fee"]] if res.get("fee") else [])
    fees = [f for f in fees if f and f.get("cost") is not None]
    if not fees:
        return None, None
    ccy = fees[0].get("currency")
    return sum((D(f["cost"]) for f in fees if f.get("currency") == ccy), ZERO), (ccy or "").upper() or None


def _fill_note(o: dict[str, Any]) -> str:
    if o["status"] == "open":
        return f"filled {fmt(o['filled'])}/{fmt(o['amount'])}; rest is resting on the book"
    if o["filled"] < o["amount"]:
        return f"partially filled {fmt(o['filled'])}/{fmt(o['amount'])}; unfilled part cancelled (IOC)"
    return "fully filled"


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def parse_ts(s: str) -> datetime:
    d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
