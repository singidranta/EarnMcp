"""Marketplace adapters: publish a listing, update its price, list sales, market research.

Real adapters exist only where a documented public API allows it:
- Gumroad (api.gumroad.com/v2): create product with files (multipart S3 upload via
  /files/presign + /files/complete), update price, list sales, price comps for a query.
- Sketchfab (api.sketchfab.com/v3): upload a model as a free showcase/portfolio piece.
  The Sketchfab Store closed (paid sales moved to Epic's Fab, which has no publishing
  API), so Sketchfab has no price and no sales here.
Everything else (CGTrader, TurboSquid, Fab, itch.io, Etsy, Telegram sticker packs...) is
"manual": export a marketplace-ready zip and follow the README.

`publish`/`update_price` are only ever called from money action handlers.
"""

from __future__ import annotations

import html
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

import httpx

from earnmod_creative.providers3d import _err


class MarketplaceError(RuntimeError):
    pass


class NotSupported(MarketplaceError):
    pass


@dataclass
class ListingDraft:
    title: str
    description: str
    tags: list[str]
    price: Decimal | None
    currency: str
    files: list[Path]  # deliverables (usually one zip)
    model_file: Path | None = None  # for 3D viewers (Sketchfab)
    live: bool = True


@dataclass
class PublishResult:
    external_id: str
    url: str | None
    status: str  # live | draft | processing
    note: str = ""


@dataclass
class Sale:
    ref: str
    external_product_id: str
    gross: Decimal
    fee: Decimal
    currency: str
    ts: str
    product_name: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


ZERO_DECIMAL = {"JPY", "KRW", "HUF", "TWD", "CLP", "ISK", "VND"}


def to_minor(amount: Decimal, currency: str) -> int:
    q = amount if currency.upper() in ZERO_DECIMAL else amount * 100
    return int(q.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def from_minor(value: Any, currency: str) -> Decimal:
    d = Decimal(str(value or 0))
    return d if currency.upper() in ZERO_DECIMAL else d / 100


class Marketplace(ABC):
    name = ""
    supports_price = True
    supports_sales = True
    ai_tags: list[str] = []  # tags the platform expects on AI-generated work
    title_max = 100
    tags_max = 20
    notes = ""

    @abstractmethod
    async def publish(self, d: ListingDraft) -> PublishResult: ...

    async def update_price(self, external_id: str, price: Decimal, currency: str) -> dict[str, Any]:
        raise NotSupported(f"{self.name} has no price to update")

    async def list_sales(self, after: str | None = None) -> list[Sale]:
        return []

    async def research(self, query: str, currency: str = "USD") -> dict[str, Any] | None:
        return None

    @classmethod
    def rules(cls) -> dict[str, Any]:
        return {"marketplace": cls.name, "title_max": cls.title_max, "tags_max": cls.tags_max,
                "supports_price": cls.supports_price, "supports_sales": cls.supports_sales,
                "required_ai_tags": cls.ai_tags, "notes": cls.notes}


def text_to_html(text: str) -> str:
    paras = [p.strip() for p in re.split(r"\n\s*\n", text.strip()) if p.strip()]
    return "".join(f"<p>{html.escape(p).replace(chr(10), '<br>')}</p>" for p in paras)


# --------------------------------------------------------------------------- Gumroad
class Gumroad(Marketplace):
    name = "gumroad"
    base_url = "https://api.gumroad.com/v2"
    title_max = 255
    tags_max = 20
    ai_tags = ["ai-generated"]
    notes = ("Digital product with the zip as its file. Price in the seller's currency. "
             "Add a cover image in the dashboard (the API takes covers only from public URLs).")
    PART = 100 * 1024 * 1024  # Gumroad's multipart part size

    def __init__(self, token: str, client: httpx.AsyncClient):
        self._token = token
        self.client = client

    def _h(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"}

    def _ok(self, r: httpx.Response, what: str) -> dict[str, Any]:
        if r.status_code >= 400:
            raise MarketplaceError(f"gumroad {what}: {_err(r)}")
        body = r.json()
        if body.get("success") is False:
            raise MarketplaceError(f"gumroad {what}: {body.get('message')}")
        return body

    async def upload_file(self, path: Path) -> str:
        size = path.stat().st_size
        pre = self._ok(await self.client.post(
            f"{self.base_url}/files/presign", json={"filename": path.name, "file_size": size},
            headers=self._h()), "presign")
        parts_done = []
        try:
            with path.open("rb") as f:
                for part in sorted(pre["parts"], key=lambda p: p["part_number"]):
                    chunk = f.read(self.PART)
                    # presigned S3 URL: never send our token there
                    r = await self.client.put(part["presigned_url"], content=chunk, timeout=600)
                    if r.status_code >= 400:
                        raise MarketplaceError(f"gumroad part upload: HTTP {r.status_code}")
                    parts_done.append({"part_number": part["part_number"],
                                       "etag": r.headers.get("etag", "").strip('"')})
            done = self._ok(await self.client.post(
                f"{self.base_url}/files/complete",
                json={"upload_id": pre["upload_id"], "key": pre["key"], "parts": parts_done},
                headers=self._h()), "complete")
        except Exception:
            await self.client.post(f"{self.base_url}/files/abort",
                                   json={"upload_id": pre["upload_id"], "key": pre["key"]},
                                   headers=self._h())
            raise
        return done["file_url"]

    async def publish(self, d: ListingDraft) -> PublishResult:
        if d.price is None:
            raise MarketplaceError("gumroad needs a price")
        files = [{"url": await self.upload_file(p), "display_name": p.stem} for p in d.files]
        body = {"name": d.title[:self.title_max], "description": text_to_html(d.description),
                "price": to_minor(d.price, d.currency), "price_currency_type": d.currency.lower(),
                "tags": d.tags[:self.tags_max], "files": files, "published": d.live}
        res = self._ok(await self.client.post(f"{self.base_url}/products", json=body,
                                              headers=self._h(), timeout=120), "create product")
        p = res.get("product") or {}
        status = "live" if p.get("published") else "draft"
        return PublishResult(str(p.get("id")), p.get("short_url"), status, res.get("warning") or "")

    async def update_price(self, external_id: str, price: Decimal, currency: str) -> dict[str, Any]:
        res = self._ok(await self.client.put(
            f"{self.base_url}/products/{external_id}",
            json={"price": to_minor(price, currency)}, headers=self._h()), "update price")
        p = res.get("product") or {}
        return {"external_id": external_id, "price_minor": p.get("price")}

    async def list_sales(self, after: str | None = None) -> list[Sale]:
        out: list[Sale] = []
        params: dict[str, Any] = {}
        if after:
            params["after"] = after[:10]
        for _ in range(50):  # hard page cap
            body = self._ok(await self.client.get(f"{self.base_url}/sales", params=params,
                                                  headers=self._h()), "sales")
            for s in body.get("sales") or []:
                if s.get("refunded") or s.get("chargebacked") or not s.get("price"):
                    continue
                cur = (s.get("currency") or "usd").upper()
                out.append(Sale(ref=str(s["id"]), external_product_id=str(s.get("product_id")),
                                gross=from_minor(s.get("price"), cur),
                                fee=from_minor(s.get("gumroad_fee"), cur), currency=cur,
                                ts=str(s.get("created_at")), product_name=s.get("product_name", "")))
            if not body.get("next_page_key"):
                break
            params["page_key"] = body["next_page_key"]
        return out

    async def research(self, query: str, currency: str = "USD") -> dict[str, Any] | None:
        body = self._ok(await self.client.get(
            f"{self.base_url}/products/comps",
            params={"query": query, "price_currency_type": currency.lower()},
            headers=self._h()), "comps")
        c = body.get("comps") or {}
        cur = (c.get("currency") or currency).upper()
        pct = {k: (str(from_minor(v, cur)) if v is not None else None)
               for k, v in (c.get("price_cents") or {}).items()}
        return {"marketplace": self.name, "query": query, "paid_listings": c.get("count"),
                "currency": cur, "price": pct, "examples": c.get("examples") or []}


# --------------------------------------------------------------------------- Sketchfab
class Sketchfab(Marketplace):
    name = "sketchfab"
    base_url = "https://api.sketchfab.com/v3"
    supports_price = False
    supports_sales = False
    title_max = 48
    tags_max = 42
    ai_tags = ["createdwithai"]
    notes = ("Free showcase/portfolio upload (drives traffic to paid listings). The Sketchfab "
             "Store is closed, so no price or sales. Sketchfab's terms require AI-generated "
             "models to be marked 'Created With AI': the tag is added automatically; check the "
             "flag in Model Properties after upload.")

    def __init__(self, token: str, client: httpx.AsyncClient):
        self._token = token
        self.client = client

    @staticmethod
    def slug(tag: str) -> str:
        return re.sub(r"[^a-z0-9-]+", "-", tag.lower()).strip("-")[:48]

    async def publish(self, d: ListingDraft) -> PublishResult:
        model = d.model_file or (d.files[0] if d.files else None)
        if model is None:
            raise MarketplaceError("sketchfab needs a model file")
        tags = []
        for t in d.tags:
            s = self.slug(t)
            if s and s not in tags:
                tags.append(s)
        data = {"name": d.title[:self.title_max], "description": d.description[:1024],
                "tags": " ".join(tags[:self.tags_max]), "isPublished": str(d.live).lower(),
                "isInspectable": "true"}
        with model.open("rb") as f:
            r = await self.client.post(f"{self.base_url}/models", data=data,
                                       files={"modelFile": (model.name, f)},
                                       headers={"Authorization": f"Token {self._token}"},
                                       timeout=600)
        if r.status_code >= 400:
            raise MarketplaceError(f"sketchfab upload: {_err(r)}")
        uid = r.json().get("uid")
        if not uid:
            raise MarketplaceError("sketchfab upload: no uid in response")
        return PublishResult(uid, f"https://sketchfab.com/3d-models/{uid}", "processing",
                             "Sketchfab processes the model for a few minutes before it is visible.")


# --------------------------------------------------------------------------- manual
AI_NOTE = ("Disclose AI generation: tick the platform's AI/'created with AI' flag if it has one "
           "and keep the disclosure line in the description. Check the platform's current "
           "AI-content policy first; some restrict or ban AI-generated assets.")
MANUAL_GUIDES: dict[str, str] = {
    "cgtrader": "CGTrader: Upload -> 3D model; attach the zip, previews and price.",
    "turbosquid": "TurboSquid: Publisher -> New product; upload the zip and previews.",
    "fab": "Fab (Epic): Publisher portal -> New listing; upload the zip and previews.",
    "itchio": "itch.io: Dashboard -> Create new project (kind: Assets); upload the zip in the "
              "web UI or with `butler push <zip> user/project:assets`.",
    "etsy": "Etsy: new listing as a digital download; attach the zip, previews as photos.",
    "telegram_stickers": "Telegram: message @Stickers -> /newpack, send each 512px PNG/WEBP "
                         "with an emoji, then /publish.",
}


def manual_guide(name: str) -> str:
    return MANUAL_GUIDES.get(name, "No API: export the zip and upload it by hand.") + " " + AI_NOTE
