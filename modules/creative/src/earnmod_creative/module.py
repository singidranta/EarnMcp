"""creative: produce and sell digital goods. "Forma" = AI 3D modelling (text/image -> 3D via
Meshy/Tripo, cleanup/export/previews via Blender or trimesh), images and Telegram sticker
packs, a catalogue with costs vs sales, publishing to Gumroad/Sketchfab, manual export
for everything else.

Money actions (only ever run through ctx.run_money_action):
  generate_3d (FEE)   - submit a paid text/image->3D task
  generate_image (FEE)- paid image generation
  publish (SALE)      - list an asset on a marketplace
  update_price (SALE) - change a listing's price
  record_sale (OTHER) - book income from a sale (positive ledger entry, fee separately)
  generation_refund (OTHER) - book a provider refund for a failed task
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import zipfile
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import httpx
from PIL import Image, ImageDraw

from earncore import ActionResult, LedgerEntry, Module, ModuleContext, Money, Opportunity
from earncore.models import ActionKind
from earnmod_creative import importer, meshtools
from earnmod_creative.blender import Blender
from earnmod_creative.catalog import Catalog, new_id, now
from earnmod_creative.external import (GUMROAD_HINT, LISTING_STATUSES, research_from_listings,
                                       sale_from_dict)
from earnmod_creative.images import (ImageGenerator, OpenAIImageGenerator, check_sticker,
                                     to_telegram_sticker)
from earnmod_creative.marketplaces import (MANUAL_GUIDES, Gumroad, ListingDraft, Marketplace,
                                           Sketchfab,
                                           manual_guide)
from earnmod_creative.providers3d import (FAILED, PROVIDERS, SECRET_KEYS, SUCCEEDED, GenRequest,
                                          Generator3D, TaskRef)

DEFAULT_3D_COST = {"meshy": "0.60", "tripo": "0.30"}
REFUNDS_FAILED = {"meshy"}  # Meshy refunds credits of failed tasks
ACTIVE_JOB = ("submitted", "queued", "running")
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
DEFAULT_DISCLOSURE = ("Disclosure: this asset was created with AI generation tools and "
                      "reviewed/processed by the seller.")
MARKET_SECRETS = {"gumroad": "CREATIVE_GUMROAD_TOKEN", "sketchfab": "CREATIVE_SKETCHFAB_TOKEN"}


def _dec(v: Any, what: str) -> Decimal:
    try:
        d = Decimal(str(v))
    except (InvalidOperation, ValueError):
        raise ValueError(f"{what}: not a number: {v!r}") from None
    if d < 0:
        raise ValueError(f"{what} must be >= 0")
    return d


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:60] or "asset"


class CreativeModule(Module):
    name = "creative"
    description = ("Digital goods: AI 3D models (Forma: Meshy/Tripo + Blender), images, "
                   "sticker packs; catalogue, publishing (Gumroad/Sketchfab), costs vs sales")

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None,
                 blender_runner: Any = None):
        self._transport = transport  # tests inject httpx.MockTransport
        self._blender_runner = blender_runner
        self._client: httpx.AsyncClient | None = None

    # ------------------------------------------------------------------ plumbing
    def client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(transport=self._transport, timeout=60,
                                             follow_redirects=True)
        return self._client

    async def stop(self, ctx: ModuleContext) -> None:
        if self._client is not None:
            await self._client.aclose()

    def gen3d(self, ctx: ModuleContext, name: str) -> Generator3D | None:
        cls = PROVIDERS.get(name)
        if cls is None:
            raise ValueError(f"unknown 3D provider {name!r}; have {sorted(PROVIDERS)}")
        key = ctx.secret(SECRET_KEYS[name], required=False)
        if not key:
            return None
        return cls(key, self.client(), base_url=ctx.config.get(f"{name}_base_url"),
                   model=ctx.config.get(f"{name}_model"))

    def imagegen(self, ctx: ModuleContext) -> ImageGenerator | None:
        key = ctx.secret("CREATIVE_OPENAI_KEY", required=False)
        if not key:
            return None
        return OpenAIImageGenerator(key, self.client(),
                                    base_url=ctx.config.get("image_base_url", "https://api.openai.com/v1"),
                                    model=ctx.config.get("image_model", "gpt-image-1"))

    def market(self, ctx: ModuleContext, name: str) -> Marketplace | None:
        cls = {"gumroad": Gumroad, "sketchfab": Sketchfab}.get(name)
        if cls is None:
            return None
        token = ctx.secret(MARKET_SECRETS[name], required=False)
        return cls(token, self.client()) if token else None

    # ------------------------------------------------------------------ setup
    def setup(self, ctx: ModuleContext) -> None:  # noqa: C901 - one place for all tools
        cfg = ctx.config
        currency = module_currency = str(cfg.get("currency", "USD")).upper()
        cat = Catalog(ctx.store, ctx.data_dir, currency)
        self.cat = cat
        blender = Blender(cfg.get("blender_path"), float(cfg.get("blender_timeout_s", 900)),
                          runner=self._blender_runner)
        self.blender = blender
        disclosure = str(cfg.get("ai_disclosure", DEFAULT_DISCLOSURE))
        max_dl = int(cfg.get("max_download_mb", 500)) * 1024 * 1024

        def cost_3d(provider: str) -> Decimal:
            table = {**DEFAULT_3D_COST, **(cfg.get("cost_per_3d") or {})}
            return _dec(table.get(provider, "1"), "cost_per_3d")

        def cost_image(n: int) -> Decimal:
            return _dec(cfg.get("cost_per_image", "0.08"), "cost_per_image") * n

        def need_asset(asset_id: str) -> dict[str, Any]:
            a = cat.get_asset(asset_id)
            if a is None:
                raise ValueError(f"no asset {asset_id}")
            return a

        def model_files(a: dict[str, Any]) -> list[Path]:
            out = [cat.abs(a["id"], f) for f in a["files"]
                   if Path(f).suffix.lstrip(".").lower() in meshtools.MODEL_EXTS]
            return [p for p in out if p.exists()]

        def primary_model(a: dict[str, Any], prefer: tuple[str, ...] = ("glb", "gltf", "obj", "fbx", "stl", "ply", "blend", "usdz", "usd", "usdc")) -> Path:
            files = model_files(a)
            for ext in prefer:
                for p in files:
                    if p.suffix.lower() == f".{ext}":
                        return p
            raise ValueError(f"asset {a['id']} has no model file yet")

        def image_files(a: dict[str, Any]) -> list[Path]:
            return [cat.abs(a["id"], f) for f in a["files"] if Path(f).suffix.lower() in IMAGE_EXTS]

        async def download(url: str, dest: Path) -> Path:
            if not url.startswith("https://"):
                raise ValueError("refusing non-https download")
            dest.parent.mkdir(parents=True, exist_ok=True)
            size = 0
            # plain request: result URLs are signed CDN links, never send our API keys there
            async with self.client().stream("GET", url, timeout=300) as r:
                r.raise_for_status()
                with dest.open("wb") as f:
                    async for chunk in r.aiter_bytes():
                        size += len(chunk)
                        if size > max_dl:
                            raise ValueError(f"download larger than {max_dl // 2**20} MB")
                        f.write(chunk)
            return dest

        # ============================================================ money actions
        async def _gen3d_handler(params: dict[str, Any]) -> ActionResult:
            job = cat.get_job(params["job_id"])
            if job is None:
                return ActionResult(ok=False, error="no such job")
            if job["status"] not in ("requested", "awaiting_approval"):
                return ActionResult(ok=False, error=f"job already {job['status']}")
            gen = self.gen3d(ctx, job["provider"])
            if gen is None:
                cat.update_job(job["id"], status="failed", error="provider key missing")
                return ActionResult(ok=False, error=f"{SECRET_KEYS[job['provider']]} is not set")
            try:
                ref = await gen.submit(GenRequest(**job["request"]))
            except Exception as e:  # noqa: BLE001 - recorded on the job, nothing booked
                cat.update_job(job["id"], status="failed", error=str(e)[:500])
                cat.update_asset(job["asset_id"], status="failed")
                raise
            cat.update_job(job["id"], status="submitted", task_id=ref.task_id)
            cost = Decimal(job["est_cost"])
            cat.add_cost(job["asset_id"], cost)
            return ActionResult(
                data={"job_id": job["id"], "task_id": ref.task_id, "provider": ref.provider},
                ledger=[LedgerEntry(amount=-cost, currency=job["currency"], category="fee",
                                    ref=job["id"], note=f"{ref.provider} {job['kind']}->3D (estimate)")])

        async def _gen3d_simulate(params: dict[str, Any]) -> ActionResult:
            job = cat.get_job(params["job_id"])
            if job is None:
                return ActionResult(ok=False, error="no such job")
            import trimesh  # local: only needed for the placeholder

            d = cat.asset_dir(job["asset_id"])
            path = d / "model.glb"
            path.write_bytes(trimesh.creation.icosphere(subdivisions=2).export(file_type="glb"))
            cat.update_job(job["id"], status="simulated", progress=100,
                           result={"note": "dry run: placeholder icosphere, provider not called"})
            cat.add_files(job["asset_id"], files=[path])
            cat.add_cost(job["asset_id"], Decimal(job["est_cost"]))
            cat.update_asset(job["asset_id"], status="ready", simulated=1)
            return ActionResult(data={"job_id": job["id"], "placeholder": str(path)})

        async def _gen3d_resolved(params: dict[str, Any], status: str) -> None:
            job = cat.get_job(params["job_id"])
            if job and job["status"] == "awaiting_approval":
                cat.update_job(job["id"], status=status)

        ctx.money_action("generate_3d", kind=ActionKind.FEE, simulate=_gen3d_simulate,
                         on_resolved=_gen3d_resolved,
                         description="paid text/image -> 3D generation task")(_gen3d_handler)

        async def _refund_handler(params: dict[str, Any]) -> ActionResult:
            job = cat.get_job(params["job_id"])
            if job is None or job["status"] != "failed" or (job["result"] or {}).get("refunded"):
                return ActionResult(ok=False, error="nothing to refund")
            amount = Decimal(job["est_cost"])
            cat.add_cost(job["asset_id"], -amount)
            cat.update_job(job["id"], result={**(job["result"] or {}), "refunded": True})
            return ActionResult(data={"job_id": job["id"], "refunded": f"{amount:f}"},
                                ledger=[LedgerEntry(amount=amount, currency=job["currency"],
                                                    category="refund", ref=job["id"],
                                                    note=f"{job['provider']} refund for failed task")])

        ctx.money_action("generation_refund", kind=ActionKind.OTHER, simulate=_refund_handler,
                         bookkeeping=True,
                         description="book a provider refund for a failed generation")(_refund_handler)

        async def _image_handler(params: dict[str, Any], simulate: bool = False) -> ActionResult:
            a = cat.get_asset(params["asset_id"])
            if a is None:
                return ActionResult(ok=False, error="no such asset")
            n = int(params.get("n", 1))
            d = cat.asset_dir(a["id"])
            start = len(image_files(a))
            paths = []
            if simulate:
                for i in range(n):
                    img = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
                    dr = ImageDraw.Draw(img)
                    dr.ellipse((64, 64, 448, 448), fill=(120, 170, 230, 255))
                    dr.text((150, 245), "DRY RUN placeholder", fill=(0, 0, 0, 255))
                    p = d / f"image_{start + i:02d}.png"
                    img.save(p)
                    paths.append(p)
            else:
                gen = self.imagegen(ctx)
                if gen is None:
                    return ActionResult(ok=False, error="CREATIVE_OPENAI_KEY is not set")
                try:
                    imgs = await gen.generate(params["prompt"], params.get("size", "1024x1024"), n,
                                              bool(params.get("transparent")),
                                              params.get("quality") or None)
                except Exception:
                    cat.update_asset(a["id"], status="failed")
                    raise
                for i, im in enumerate(imgs):
                    p = d / f"image_{start + i:02d}.{im.ext}"
                    p.write_bytes(im.data)
                    paths.append(p)
            cost = Decimal(params["cost"])
            cat.add_files(a["id"], files=paths, previews=paths)
            cat.add_cost(a["id"], cost)
            cat.update_asset(a["id"], status="ready", simulated=int(simulate or a["simulated"]))
            res = ActionResult(data={"asset_id": a["id"], "files": [p.name for p in paths]})
            if not simulate:
                res.ledger = [LedgerEntry(amount=-cost, currency=params["currency"], category="fee",
                                          ref=a["id"], note=f"image generation x{n} (estimate)")]
            return res

        async def _image_simulate(params: dict[str, Any]) -> ActionResult:
            return await _image_handler(params, simulate=True)

        ctx.money_action("generate_image", kind=ActionKind.FEE, simulate=_image_simulate,
                         description="paid image generation")(_image_handler)

        async def _publish_handler(params: dict[str, Any], simulate: bool = False) -> ActionResult:
            a = cat.get_asset(params["asset_id"])
            if a is None:
                return ActionResult(ok=False, error="no such asset")
            mk = params["marketplace"]
            price = Decimal(params["price"]) if params.get("price") else None
            zip_path = Path(params["zip_path"])
            if simulate:
                lst = cat.add_listing(a["id"], mk, f"sim-{new_id('x')}", None,
                                      params.get("price"), params["currency"], "simulated",
                                      "dry run: nothing uploaded", simulated=True)
                return ActionResult(data={"listing": lst})
            m = self.market(ctx, mk)
            if m is None:
                return ActionResult(ok=False, error=f"{MARKET_SECRETS.get(mk, mk)} is not set")
            model = None
            if a["kind"] == "model3d":
                try:
                    model = primary_model(a, ("glb", "fbx", "obj", "gltf", "stl"))
                except ValueError:
                    model = None
            tags = list(a["tags"])
            if a["ai_generated"]:  # platform's AI-content tag(s), e.g. Sketchfab "createdwithai"
                tags += [t for t in m.ai_tags if t not in tags]
            draft = ListingDraft(title=a["title"], description=a["description"] or "",
                                 tags=tags, price=price, currency=params["currency"],
                                 files=[zip_path], model_file=model, live=bool(params.get("live", True)))
            res = await m.publish(draft)
            lst = cat.add_listing(a["id"], mk, res.external_id, res.url, params.get("price"),
                                  params["currency"], res.status, res.note)
            cat.update_asset(a["id"], status="listed",
                             price=params.get("price") or a["price"])
            fee = Decimal(params.get("listing_fee") or 0)
            ledger = [LedgerEntry(amount=-fee, currency=params["currency"], category="fee",
                                  ref=res.external_id, note=f"{mk} listing fee")] if fee else []
            return ActionResult(data={"listing": lst}, ledger=ledger)

        async def _publish_simulate(params: dict[str, Any]) -> ActionResult:
            return await _publish_handler(params, simulate=True)

        ctx.money_action("publish", kind=ActionKind.SALE, simulate=_publish_simulate,
                         description="list an asset for sale / showcase")(_publish_handler)

        async def _price_handler(params: dict[str, Any], simulate: bool = False) -> ActionResult:
            lst = cat.get_listing(params["listing_id"])
            if lst is None:
                return ActionResult(ok=False, error="no such listing")
            if not simulate and not lst["simulated"]:
                m = self.market(ctx, lst["marketplace"])
                if m is None:
                    return ActionResult(ok=False, error=f"{lst['marketplace']}: no API access")
                await m.update_price(lst["external_id"], Decimal(params["price"]), lst["currency"])
            cat.update_listing(lst["id"], price=params["price"])
            cat.update_asset(lst["asset_id"], price=params["price"])
            return ActionResult(data={"listing_id": lst["id"], "price": params["price"],
                                      "simulated": simulate})

        async def _price_simulate(params: dict[str, Any]) -> ActionResult:
            return await _price_handler(params, simulate=True)

        ctx.money_action("update_price", kind=ActionKind.SALE, simulate=_price_simulate,
                         description="change a listing's price")(_price_handler)

        async def _sale_handler(params: dict[str, Any], simulate: bool = False) -> ActionResult:
            gross, fee = Decimal(params["gross"]), Decimal(params.get("fee") or 0)
            cur = params["currency"].upper()
            sid = cat.add_sale(params.get("asset_id"), params.get("listing_id"),
                               params["marketplace"], params["ref"], gross, fee, cur,
                               params.get("ts"), params.get("note", ""), simulate)
            if sid is None:
                return ActionResult(ok=False, error="sale already recorded")
            ledger = [LedgerEntry(amount=gross, currency=cur, category="income",
                                  ref=params["ref"], note=f"{params['marketplace']} sale")]
            if fee:
                ledger.append(LedgerEntry(amount=-fee, currency=cur, category="fee",
                                          ref=params["ref"], note=f"{params['marketplace']} fee"))
            return ActionResult(data={"sale_id": sid, "net": f"{gross - fee:f} {cur}"}, ledger=ledger)

        async def _sale_simulate(params: dict[str, Any]) -> ActionResult:
            return await _sale_handler(params, simulate=True)

        ctx.money_action("record_sale", kind=ActionKind.OTHER, simulate=_sale_simulate,
                         bookkeeping=True,
                         description="book income from a sale")(_sale_handler)

        # ============================================================ tools: info
        @ctx.tool()
        async def capabilities() -> dict[str, Any]:
            """What this module can use right now: 3D/image providers (key set?, cost estimate
            per call), Blender availability, marketplaces with API access and manual-only ones.
            No secrets are returned."""
            return {
                "currency": currency, "dry_run": ctx.dry_run, "mode": ctx.mode.value,
                "generators_3d": {n: {"configured": bool(ctx.secret(SECRET_KEYS[n], required=False)),
                                      "secret": SECRET_KEYS[n], "cost_per_call": f"{cost_3d(n):f}"}
                                  for n in PROVIDERS},
                "image": {"configured": bool(ctx.secret("CREATIVE_OPENAI_KEY", required=False)),
                          "model": cfg.get("image_model", "gpt-image-1"),
                          "cost_per_image": f"{cost_image(1):f}"},
                "blender": {"available": blender.available(), "path": blender.path,
                            "version": await blender.version() if blender.available() else None},
                "mesh_fallback": {"inspect": True, "convert_formats": sorted(meshtools.TRIMESH_OUT),
                                  "previews": "flat-shaded software renderer"},
                "marketplaces_api": {n: {"configured": self.market(ctx, n) is not None,
                                         **cls.rules()}
                                     for n, cls in (("gumroad", Gumroad), ("sketchfab", Sketchfab))},
                "marketplaces_manual": sorted(MANUAL_GUIDES),
                **({} if self.market(ctx, "gumroad") else {"hint": GUMROAD_HINT}),
            }

        # ============================================================ tools: briefs
        @ctx.tool()
        async def create_brief(niche: str, brief: str, kind: str = "model3d", count: int = 1,
                               style: str = "", target_price: str = "", notes: str = "") -> dict[str, Any]:
            """Save a production brief: `niche` (e.g. "low-poly fantasy props"), `brief` (what to
            make, for whom), `kind` model3d | image | sticker_pack, `count` assets planned,
            `style`, `target_price` (in the module currency). Returns the brief with its id;
            pass brief_id to the generate tools to group assets."""
            if kind not in ("model3d", "image", "sticker_pack"):
                return {"error": "kind must be model3d, image or sticker_pack"}
            if target_price:
                _dec(target_price, "target_price")
            return cat.create_brief(niche, brief, kind, max(1, int(count)), style,
                                    target_price or None, notes)

        @ctx.tool()
        async def list_briefs(limit: int = 50) -> list[dict[str, Any]]:
            """Saved briefs, newest first."""
            return cat.list_briefs(limit)

        # ============================================================ tools: generation
        @ctx.tool()
        async def generate_3d(prompt: str = "", image_path: str = "", image_url: str = "",
                              provider: str = "", title: str = "", asset_id: str = "",
                              brief_id: str = "", texture: bool = True, pbr: bool = True,
                              target_polycount: int = 0, options: dict[str, Any] | None = None
                              ) -> dict[str, Any]:
            """Generate a 3D model (paid; goes through the money guard). Text->3D with `prompt`,
            or image->3D with `image_path` (local file) / `image_url`. `provider` meshy | tripo
            (default from config). `target_polycount` 0 = provider default. `options` are passed
            to the provider API as-is. Creates the asset (or adds to `asset_id`) and a job; the
            background poller downloads .glb/.fbx/.obj/.usdz + textures when the task finishes.
            Cost per call = config cost_per_3d[provider]. Returns job_id, asset_id and the guard
            status (executed | simulated | pending approval | denied | failed)."""
            provider = provider or str(cfg.get("default_3d_provider", "meshy"))
            if provider not in PROVIDERS:
                return {"error": f"unknown provider {provider}; have {sorted(PROVIDERS)}"}
            req = GenRequest(prompt=prompt or None, image_url=image_url or None,
                             image_path=image_path or None, texture=texture, pbr=pbr,
                             target_polycount=target_polycount or None, options=options or {})
            try:
                req.validate()
            except ValueError as e:
                return {"error": str(e)}
            if image_url and not image_url.startswith("https://"):
                return {"error": "image_url must be https"}
            if not ctx.dry_run and self.gen3d(ctx, provider) is None:
                return {"error": f"{SECRET_KEYS[provider]} is not set in .env"}
            if asset_id:
                if cat.get_asset(asset_id) is None:
                    return {"error": f"no asset {asset_id}"}
                cat.update_asset(asset_id, status="generating")
            else:
                if brief_id and cat.get_brief(brief_id) is None:
                    return {"error": f"no brief {brief_id}"}
                asset_id = cat.create_asset(
                    "model3d", title or (prompt[:60] if prompt else Path(image_path or image_url).stem),
                    brief_id or None, {"provider": provider, "prompt": prompt,
                                       "image": image_path or image_url}, status="generating")["id"]
            cost = cost_3d(provider)
            job = cat.create_job(asset_id, provider, req.mode, {
                "prompt": req.prompt, "image_url": req.image_url, "image_path": req.image_path,
                "texture": texture, "pbr": pbr, "target_polycount": req.target_polycount,
                "options": req.options}, cost, currency)
            res = await ctx.run_money_action(
                "generate_3d", {"job_id": job["id"]}, cost=Money(amount=cost, currency=currency),
                counterparty=provider,
                summary=f"{provider} {req.mode}->3D '{(prompt or image_path or image_url)[:60]}' "
                        f"for ~{cost} {currency}")
            if res["status"] == "pending":
                cat.update_job(job["id"], status="awaiting_approval", approval_id=res.get("approval_id"))
            elif res["status"] == "denied":
                cat.update_job(job["id"], status="denied", error=res.get("reason"))
                cat.update_asset(asset_id, status="draft")
            return {"job_id": job["id"], "asset_id": asset_id, **res}

        @ctx.tool()
        async def jobs(status: str = "", asset_id: str = "", limit: int = 50) -> list[dict[str, Any]]:
            """Generation jobs (newest first). status: requested | awaiting_approval | submitted |
            queued | running | downloaded | failed | denied | simulated."""
            return cat.list_jobs((status,) if status else (), asset_id, limit)

        async def poll_once() -> list[dict[str, Any]]:
            changed = []
            for job in cat.list_jobs(ACTIVE_JOB):
                gen = self.gen3d(ctx, job["provider"])
                if gen is None:
                    continue
                try:
                    st = await gen.poll(TaskRef(job["provider"], job["task_id"], job["kind"]))
                except Exception as e:  # noqa: BLE001 - transient; try again next round
                    ctx.log.warning("poll %s failed: %s", job["id"], e)
                    continue
                if st.status == SUCCEEDED:
                    try:
                        await fetch_results(job, st)
                    except Exception as e:  # noqa: BLE001
                        cat.update_job(job["id"], error=f"download failed: {e}"[:500])
                        continue
                    changed.append({"job_id": job["id"], "status": "downloaded"})
                    await ctx.notify(f"3D model ready: asset {job['asset_id']} (job {job['id']})")
                elif st.status == FAILED:
                    cat.update_job(job["id"], status="failed", error=st.error,
                                   result={"raw_cost": st.raw_cost})
                    cat.update_asset(job["asset_id"], status="failed")
                    changed.append({"job_id": job["id"], "status": "failed", "error": st.error})
                    if job["provider"] in REFUNDS_FAILED:
                        await ctx.run_money_action(
                            "generation_refund", {"job_id": job["id"]}, cost=None,
                            summary=f"book {job['provider']} refund {job['est_cost']} {job['currency']} "
                                    f"for failed job {job['id']}")
                elif st.status != job["status"] or st.progress != job["progress"]:
                    cat.update_job(job["id"], status=st.status, progress=st.progress)
            return changed

        async def fetch_results(job: dict[str, Any], st: Any) -> None:
            d = cat.asset_dir(job["asset_id"])
            files, previews = [], []
            for fmt, url in st.model_urls.items():
                files.append(await download(url, d / f"model.{fmt}"))
            for name, url in st.texture_urls.items():
                files.append(await download(url, d / "textures" / f"{_slug(name)}.png"))
            if st.preview_url:
                previews.append(await download(st.preview_url, d / "previews" / "provider.png"))
            cat.add_files(job["asset_id"], files=files, previews=previews)
            cat.update_job(job["id"], status="downloaded", progress=100,
                           result={"files": [p.name for p in files], "raw_cost": st.raw_cost})
            cat.update_asset(job["asset_id"], status="ready")

        @ctx.tool()
        async def poll_jobs() -> dict[str, Any]:
            """Check running 3D tasks now (the background poller also does this) and download
            finished models into the asset folder. Free."""
            return {"changed": await poll_once(),
                    "still_running": len(cat.list_jobs(ACTIVE_JOB))}

        @ctx.background(interval=float(cfg.get("poll_every_s", 20)))
        async def poll_generation_jobs() -> None:
            await poll_once()

        @ctx.tool()
        async def generate_image(prompt: str, size: str = "1024x1024", n: int = 1,
                                 transparent: bool = False, quality: str = "", title: str = "",
                                 asset_id: str = "", brief_id: str = "") -> dict[str, Any]:
            """Generate images (paid; money guard). `size` e.g. 1024x1024 / 1536x1024,
            `n` 1-10, `transparent` background (good for stickers / image->3D input),
            `quality` low|medium|high (gpt-image). Cost = config cost_per_image * n.
            Adds files to `asset_id` or creates a new image asset."""
            n = max(1, min(int(n), 10))
            if not ctx.dry_run and self.imagegen(ctx) is None:
                return {"error": "CREATIVE_OPENAI_KEY is not set in .env"}
            if asset_id:
                if cat.get_asset(asset_id) is None:
                    return {"error": f"no asset {asset_id}"}
            else:
                if brief_id and cat.get_brief(brief_id) is None:
                    return {"error": f"no brief {brief_id}"}
                asset_id = cat.create_asset("image", title or prompt[:60], brief_id or None,
                                            {"provider": "openai", "prompt": prompt},
                                            status="generating")["id"]
            cost = cost_image(n)
            res = await ctx.run_money_action(
                "generate_image", {"asset_id": asset_id, "prompt": prompt, "size": size, "n": n,
                                   "transparent": transparent, "quality": quality,
                                   "cost": str(cost), "currency": currency},
                cost=Money(amount=cost, currency=currency), counterparty="openai",
                summary=f"{n} image(s) '{prompt[:60]}' for ~{cost} {currency}")
            return {"asset_id": asset_id, **res}

        @ctx.tool()
        async def make_sticker_pack(source_asset_ids: list[str] | None = None,
                                    image_paths: list[str] | None = None, title: str = "",
                                    fmt: str = "png", brief_id: str = "") -> dict[str, Any]:
            """Build a Telegram sticker pack asset from image assets and/or local image files:
            each image is trimmed, resized so one side is exactly 512 px (other <= 512),
            transparency kept, saved as PNG or WEBP (`fmt`) under 512 KB. Max 120 stickers.
            Free (local processing)."""
            sources: list[Path] = []
            for aid in source_asset_ids or []:
                a = cat.get_asset(aid)
                if a is None:
                    return {"error": f"no asset {aid}"}
                sources += image_files(a)
            sources += [Path(p) for p in image_paths or []]
            sources = [p for p in sources if p.suffix.lower() in IMAGE_EXTS and p.is_file()]
            if not sources:
                return {"error": "no images found"}
            if len(sources) > 120:
                return {"error": "a Telegram pack holds at most 120 stickers"}
            pack = cat.create_asset("sticker_pack", title or "Sticker pack", brief_id or None,
                                    {"sources": source_asset_ids or [], "paths": image_paths or []})
            d = cat.asset_dir(pack["id"]) / "stickers"
            out, report = [], []
            for i, src in enumerate(sources):
                try:
                    p = to_telegram_sticker(src, d, fmt)
                    target = d / f"sticker_{i:03d}{p.suffix}"
                    p.rename(target)
                    out.append(target)
                    report.append(check_sticker(target))
                except Exception as e:  # noqa: BLE001
                    report.append({"file": src.name, "ok": False, "error": str(e)})
            cost = sum((Decimal(cat.get_asset(a)["cost_spent"]) for a in source_asset_ids or []
                        if cat.get_asset(a)), Decimal(0))
            cat.add_files(pack["id"], files=out, previews=out[:4])
            cat.update_asset(pack["id"], status="ready" if out else "failed",
                             cost_spent=str(cost))
            return {"asset_id": pack["id"], "stickers": report,
                    "how_to_publish": manual_guide("telegram_stickers")}

        # ============================================================ tools: 3D processing
        @ctx.tool()
        async def inspect_model(asset_id: str = "", path: str = "") -> dict[str, Any]:
            """Inspect a model (pure Python, no Blender): vertices, faces (poly count), bounds,
            extents, watertight, textured. Give `asset_id` (its main model) or a file `path`."""
            p = Path(path) if path else primary_model(need_asset(asset_id))
            if not p.is_file():
                return {"error": f"file not found: {p}"}
            if p.suffix.lstrip(".").lower() not in meshtools.TRIMESH_IN:
                return {"error": f"{p.suffix} needs Blender; convert to glb first"}
            return meshtools.inspect(p)

        @ctx.tool()
        async def convert_model(asset_id: str, formats: list[str], recenter: bool = False,
                                target_size: float = 0) -> dict[str, Any]:
            """Export the asset's main model to other formats into its `export/` folder.
            glb/gltf/obj/stl/ply/off via trimesh (always available); fbx/usdz/blend need
            Blender. `recenter` puts the bottom-centre at the origin; `target_size` scales the
            largest side to that many units (metres). Free."""
            a = need_asset(asset_id)
            src = primary_model(a)
            out_dir = cat.asset_dir(asset_id) / "export"
            done, errors = {}, {}
            need_blender = []
            for fmt in [f.lower().lstrip(".") for f in formats]:
                if fmt in meshtools.TRIMESH_OUT:
                    try:
                        p = meshtools.convert(src, out_dir / f"model.{fmt}", recenter, target_size or None)
                        done[fmt] = cat.rel(asset_id, p)
                    except Exception as e:  # noqa: BLE001
                        errors[fmt] = str(e)
                elif fmt in meshtools.BLENDER_ONLY:
                    need_blender.append(fmt)
                else:
                    errors[fmt] = "unsupported format"
            if need_blender:
                if not blender.available():
                    for f in need_blender:
                        errors[f] = "needs Blender (not found: install it or set blender_path)"
                else:
                    rep = await blender.process(src, out_dir, need_blender, cleanup=False,
                                                recenter=recenter, target_size=target_size or None)
                    for f, p in (rep.get("outputs") or {}).items():
                        done[f] = cat.rel(asset_id, Path(p))
                    errors.update(rep.get("errors") or {})
                    if not rep.get("ok"):
                        errors["blender"] = rep.get("error")
            cat.add_files(asset_id, files=[cat.abs(asset_id, r) for r in done.values()])
            return {"asset_id": asset_id, "outputs": done, "errors": errors}

        @ctx.tool()
        async def blender_process(asset_id: str, formats: list[str] | None = None,
                                  cleanup: bool = True, decimate_ratio: float = 0,
                                  target_faces: int = 0, recenter: bool = True,
                                  target_size: float = 0) -> dict[str, Any]:
            """Headless Blender pipeline on the asset's main model: import, cleanup (merge
            by distance, delete loose, fix normals), decimate (`decimate_ratio` 0-1 or
            `target_faces`), recenter (bottom-centre at origin), scale (`target_size` = largest
            side in metres), export to `formats` (default glb, fbx, obj, usdz) into `blender/`.
            Reports unavailable if Blender isn't installed. Free (local)."""
            if not blender.available():
                return {"available": False,
                        "error": "Blender not found: install it or set [modules.creative].blender_path. "
                                 "Use convert_model / inspect_model (pure Python) meanwhile."}
            a = need_asset(asset_id)
            src = primary_model(a)
            out_dir = cat.asset_dir(asset_id) / "blender"
            rep = await blender.process(src, out_dir, formats or ["glb", "fbx", "obj", "usdz"],
                                        cleanup=cleanup, decimate_ratio=decimate_ratio or None,
                                        target_faces=target_faces or None, recenter=recenter,
                                        target_size=target_size or None)
            outs = [Path(p) for p in (rep.get("outputs") or {}).values() if Path(p).exists()]
            cat.add_files(asset_id, files=outs)
            rep["outputs"] = {k: cat.rel(asset_id, Path(v)) for k, v in (rep.get("outputs") or {}).items()
                              if Path(v).exists()}
            return {"asset_id": asset_id, **rep}

        @ctx.tool()
        async def render_previews(asset_id: str, frames: int = 8, size: int = 768,
                                  renderer: str = "auto") -> dict[str, Any]:
            """Render turntable preview PNGs (transparent background) for a 3D asset into
            `previews/`. renderer: auto (Blender if installed, else built-in) | blender |
            builtin (flat-shaded, no textures). Free (local)."""
            a = need_asset(asset_id)
            src = primary_model(a)
            out_dir = cat.asset_dir(asset_id) / "previews"
            frames = max(1, min(int(frames), 72))
            use_blender = renderer == "blender" or (renderer == "auto" and blender.available())
            if use_blender:
                if not blender.available():
                    return {"error": "Blender not found; use renderer='builtin'"}
                rep = await blender.render(src, out_dir, frames, size)
                if not rep.get("ok"):
                    return {"asset_id": asset_id, **rep}
                paths = [Path(p) for p in rep.get("outputs", [])]
            else:
                if src.suffix.lstrip(".").lower() not in meshtools.TRIMESH_IN:
                    return {"error": "built-in renderer reads glb/gltf/obj/stl/ply only"}
                paths = meshtools.render_turntable(src, out_dir, frames, min(size, 1024))
            cat.add_files(asset_id, previews=paths)
            return {"asset_id": asset_id, "renderer": "blender" if use_blender else "builtin",
                    "previews": [cat.rel(asset_id, p) for p in paths]}

        # ============================================================ tools: import
        def _ingest(a_kind: str, title: str, brief_id: str, meta: dict[str, Any], ai: bool,
                    items: list[tuple[Path, str]]) -> tuple[str, list[Path]]:
            asset = cat.create_asset(a_kind, title.strip(), brief_id or None, meta,
                                     status="importing", ai_generated=ai)
            try:
                copied = importer.copy_into(items, cat.asset_dir(asset["id"]))
            except Exception:
                cat.update_asset(asset["id"], status="failed")
                raise
            previews = [p for p in copied if p.suffix.lower() in IMAGE_EXTS] if a_kind == "image" else []
            cat.add_files(asset["id"], files=copied, previews=previews)
            return asset["id"], copied

        async def _finish_import(aid: str, copied: list[Path], inspect: bool,
                                 convert: bool) -> dict[str, Any]:
            a = need_asset(aid)
            out: dict[str, Any] = {"asset_id": aid, "kind": a["kind"],
                                   "ai_generated": bool(a["ai_generated"])}
            warnings: list[str] = []
            if a["kind"] == "model3d":
                models = [p for p in copied if p.suffix.lower() in importer.MODEL_EXTS]
                if not models:
                    cat.update_asset(aid, status="failed")
                    return {**out, "status": "failed", "error": "no model file among the imported files"}
                readable = [p for p in models if p.suffix.lstrip(".").lower() in meshtools.TRIMESH_IN]
                if not readable and convert:
                    src = importer.main_model(models)
                    if blender.available():  # e.g. .blend/.fbx only: make a glb for the pipeline
                        rep = await blender.process(src, cat.asset_dir(aid) / "blender", ["glb"],
                                                    cleanup=False, recenter=False)
                        glb = (rep.get("outputs") or {}).get("glb")
                        if rep.get("ok") and glb and Path(glb).exists():
                            cat.add_files(aid, files=[Path(glb)])
                        else:
                            warnings.append("Blender glb conversion failed: "
                                            f"{rep.get('error') or rep.get('errors')}")
                    else:
                        warnings.append(f"only a {src.suffix} model: install Blender (or also import "
                                        "a .glb) for inspect / convert / built-in previews")
                main = primary_model(need_asset(aid))
                out["main_file"] = cat.rel(aid, main)
                if inspect and main.suffix.lstrip(".").lower() in meshtools.TRIMESH_IN:
                    try:
                        out["stats"] = meshtools.inspect(main)
                    except Exception as e:  # noqa: BLE001
                        warnings.append(f"inspect failed: {e}")
            else:
                imgs = image_files(a)
                if not imgs:
                    cat.update_asset(aid, status="failed")
                    return {**out, "status": "failed",
                            "error": f"no {'/'.join(sorted(IMAGE_EXTS))} image among the imported files"}
                out["main_file"] = cat.rel(aid, imgs[0])
                if inspect:
                    sizes = {}
                    for p in imgs[:50]:
                        try:
                            with Image.open(p) as im:
                                sizes[cat.rel(aid, p)] = [im.width, im.height]
                        except Exception as e:  # noqa: BLE001
                            warnings.append(f"{p.name}: not a readable image ({e})")
                    out["stats"] = {"images": len(imgs), "sizes": sizes}
            src_meta = {**(need_asset(aid)["source"] or {}), "main_file": out["main_file"]}
            cat.update_asset(aid, status="ready", source=src_meta)
            a = need_asset(aid)
            out.update(status="ready", files=a["files"], previews=a["previews"],
                       folder=str(cat.asset_dir(aid)),
                       next=("creative_render_previews -> creative_listing_template -> "
                             "creative_set_listing_copy -> creative_export_zip / creative_publish"
                             if a["kind"] == "model3d" else
                             "creative_listing_template -> creative_set_listing_copy -> "
                             "creative_export_zip / creative_publish / creative_make_sticker_pack"))
            if warnings:
                out["warnings"] = warnings
            return out

        def _import_limits() -> tuple[int, int]:
            per_file = int(cfg.get("import_max_mb", cfg.get("max_download_mb", 500))) * 2**20
            total = int(cfg.get("import_max_total_mb", 2000)) * 2**20
            return per_file, total

        @ctx.tool()
        async def import_asset(paths: list[str], kind: str, title: str, brief_id: str = "",
                               source: str = "manual", notes: str = "", license: str = "",
                               ai_generated: bool | None = None, inspect: bool = True,
                               convert: bool = True) -> dict[str, Any]:
            """Bring files made OUTSIDE this module (your own Blender script, another AI tool
            such as ElevenLabs, hand work) into the catalogue so every asset tool works on
            them: inspect_model, blender_process, convert_model, render_previews,
            listing_template, set_listing_copy, export_zip, publish, make_sticker_pack. Free.
            `paths`: absolute paths of files and/or folders (folders keep their layout, e.g.
            .gltf + textures/; hidden files and symlinks inside are skipped, symlinked paths
            refused; size limits `import_max_mb` per file / `import_max_total_mb`).
            `kind`: 3d | image. 3D needs a model file (glb, gltf, blend, fbx, obj, usdz, stl,
            ply...); main model = glb > gltf > obj > fbx > stl > ply > blend; with only
            .blend/.fbx and Blender installed a glb is made for the pipeline (`convert`).
            `source`: manual | blender_script | procedural (NOT AI-generated) or elevenlabs |
            meshy | tripo | openai | midjourney... (AI). `ai_generated` overrides and is
            required for other sources: AI work gets the AI disclosure + marketplace AI tags,
            hand/procedural work must not. `license`: text put in the zip README.
            Returns asset_id, main_file, files and (if `inspect`) model stats / image sizes."""
            try:
                a_kind = importer.normalize_kind(kind)
                ai = importer.infer_ai(source, ai_generated)
                if not title.strip():
                    raise importer.ImportError_("title is required")
                if brief_id and cat.get_brief(brief_id) is None:
                    raise importer.ImportError_(f"no brief {brief_id}")
                items = importer.collect(paths, a_kind, *_import_limits())
                meta = {"provider": source.strip().lower() or "manual", "imported": True,
                        "ai_generated": ai, "origin": [str(p) for p in paths], "notes": notes,
                        "license": license or None, "imported_at": now()}
                aid, copied = _ingest(a_kind, title, brief_id, meta, ai, items)
            except (importer.ImportError_, OSError) as e:
                return {"error": str(e)}
            return await _finish_import(aid, copied, inspect, convert)

        @ctx.tool()
        async def blender_build(script_path: str, title: str, brief_id: str = "",
                                notes: str = "", license: str = "", ai_generated: bool = False,
                                inspect: bool = True) -> dict[str, Any]:
            """Run a Blender Python build script you wrote (procedural modelling) headless
            and import its output as a 3D asset (like creative_import_asset with
            source=blender_script, not AI-generated unless `ai_generated`). Runs
            `blender -b --factory-startup --python <script> -- <out_dir>`: the script must
            save its results (.glb preferred, plus .blend/.fbx/textures if wanted) into
            out_dir = sys.argv[-1]. A copy of the script is kept in the asset's
            provenance/ folder (not shipped to buyers). Needs Blender and config
            `allow_blender_build = true` (it executes arbitrary code). Free (local)."""
            if not cfg.get("allow_blender_build", False):
                return {"error": "disabled: set [modules.creative].allow_blender_build = true "
                                 "(runs arbitrary Python inside Blender), or run Blender yourself "
                                 "and use creative_import_asset"}
            if not blender.available():
                return {"available": False, "error": "Blender not found: install it or set blender_path"}
            if not title.strip():
                return {"error": "title is required"}
            if brief_id and cat.get_brief(brief_id) is None:
                return {"error": f"no brief {brief_id}"}
            script = Path(os.path.expanduser(script_path))
            if not script.is_absolute() or script.suffix.lower() != ".py":
                return {"error": "script_path must be an absolute path to a .py file"}
            try:
                if not stat.S_ISREG(script.lstat().st_mode):
                    return {"error": f"{script}: not a regular file (symlinks are refused)"}
                code = script.read_bytes()
            except OSError as e:
                return {"error": str(e)}
            build_dir = ctx.data_dir / "builds" / new_id("bld")
            out_dir = build_dir / "out"
            out_dir.mkdir(parents=True)
            (build_dir / "build_script.py").write_bytes(code)
            rc, log = await blender.run_script(build_dir / "build_script.py", out_dir)
            if rc != 0:
                return {"error": f"blender exited {rc}", "log_tail": log[-1500:],
                        "build_dir": str(build_dir)}
            meta = {"provider": "blender_script", "imported": True, "ai_generated": ai_generated,
                    "script": script.name, "script_sha256": hashlib.sha256(code).hexdigest(),
                    "notes": notes, "license": license or None, "imported_at": now()}
            try:
                items = importer.collect([str(out_dir)], "model3d", *_import_limits())
                aid, copied = _ingest("model3d", title, brief_id, meta, ai_generated, items)
            except (importer.ImportError_, OSError) as e:
                return {"error": f"build produced nothing importable: {e}", "log_tail": log[-1500:],
                        "build_dir": str(build_dir)}
            prov = cat.asset_dir(aid) / "provenance"
            prov.mkdir(exist_ok=True)
            (prov / script.name).write_bytes(code)  # kept with the asset, not in its files/zip
            shutil.rmtree(build_dir, ignore_errors=True)
            return await _finish_import(aid, copied, inspect, True)

        # ============================================================ tools: catalogue
        @ctx.tool()
        async def list_assets(kind: str = "", status: str = "", brief_id: str = "",
                              limit: int = 50) -> list[dict[str, Any]]:
            """Catalogue: assets with title, tags, files, previews, cost spent, price.
            Filters: kind (model3d|image|sticker_pack), status (draft|generating|ready|failed|listed)."""
            return [{k: a[k] for k in ("id", "kind", "status", "title", "tags", "price", "currency",
                                       "cost_spent", "brief_id", "simulated", "created_at")}
                    | {"files": len(a["files"]), "previews": len(a["previews"])}
                    for a in cat.list_assets(kind, status, brief_id, limit)]

        @ctx.tool()
        async def get_asset(asset_id: str) -> dict[str, Any]:
            """Full asset record: files (relative to its folder), previews, copy, jobs,
            listings, sales and its own P&L (cost vs net sales)."""
            a = need_asset(asset_id)
            return {**a, "folder": str(cat.asset_dir(asset_id)),
                    "jobs": cat.list_jobs((), asset_id),
                    "listings": cat.listings(asset_id), "sales": cat.sales(asset_id),
                    "pnl": cat.asset_pnl(a)}

        @ctx.tool()
        async def listing_template(asset_id: str, marketplace: str = "gumroad") -> dict[str, Any]:
            """Everything needed to write listing copy, as structured fields for YOU to fill
            (this tool writes no marketing text): facts about the asset (poly count, formats,
            size, textures), the brief, marketplace limits, required AI-disclosure tags/text
            and real price comps if researched. Then call creative_set_listing_copy."""
            a = need_asset(asset_id)
            facts: dict[str, Any] = {"kind": a["kind"], "files": a["files"],
                                     "formats": sorted({Path(f).suffix.lstrip(".") for f in a["files"]})}
            if a["kind"] == "model3d":
                try:
                    facts["model"] = meshtools.inspect(primary_model(a, ("glb", "gltf", "obj", "stl", "ply")))
                except Exception as e:  # noqa: BLE001
                    facts["model_error"] = str(e)
            if a["kind"] == "sticker_pack":
                facts["stickers"] = len(a["files"])
            m_cls = {"gumroad": Gumroad, "sketchfab": Sketchfab}.get(marketplace)
            rules = m_cls.rules() if m_cls else {"marketplace": marketplace,
                                                       "manual": manual_guide(marketplace)}
            brief = cat.get_brief(a["brief_id"]) if a["brief_id"] else None
            comps = [r for r in cat.latest_research()
                     if brief and brief["niche"].lower() in r["query"].lower()]
            return {
                "asset_id": asset_id, "facts": facts, "brief": brief, "rules": rules,
                "current": {"title": a["title"], "description": a["description"],
                            "tags": a["tags"], "price": a["price"], "currency": a["currency"]},
                "fields_to_fill": {
                    "title": f"<= {rules.get('title_max', 100)} chars, concrete: what it is + style + use",
                    "description": "plain text paragraphs: what's included (formats, poly count, textures), "
                                   "use cases, license summary. The AI disclosure line is appended automatically.",
                    "tags": f"<= {rules.get('tags_max', 20)} lowercase search terms buyers use",
                    "price": f"decimal in {a['currency']}"},
                "ai_disclosure": ({"ai_generated": True, "text": disclosure,
                                   "required_tags": rules.get("required_ai_tags", [])}
                                  if a["ai_generated"] else
                                  {"ai_generated": False, "text": None, "required_tags": [],
                                   "note": "not AI-generated: do not add AI tags or disclosure"}),
                "price_comps": comps,
            }

        @ctx.tool()
        async def set_listing_copy(asset_id: str, title: str, description: str,
                                   tags: list[str], price: str = "") -> dict[str, Any]:
            """Save the listing copy you wrote for an asset. AI-generated assets automatically
            get the disclosure sentence appended to the description and the 'ai-generated'
            tag (marketplaces' AI-content rules). `price` in the module currency."""
            a = need_asset(asset_id)
            if not title.strip() or not description.strip():
                return {"error": "title and description are required"}
            clean = []
            for t in tags:
                t = t.strip().lower()
                if t and t not in clean:
                    clean.append(t)
            if a["ai_generated"]:
                if disclosure.strip() not in description:
                    description = description.rstrip() + "\n\n" + disclosure
                if "ai-generated" not in clean:
                    clean.append("ai-generated")
            fields: dict[str, Any] = {"title": title.strip(), "description": description,
                                      "tags": clean}
            if price:
                fields["price"] = f"{_dec(price, 'price'):f}"
            cat.update_asset(asset_id, **fields)
            return {k: v for k, v in need_asset(asset_id).items()
                    if k in ("id", "title", "description", "tags", "price", "currency")}

        def build_zip(a: dict[str, Any], marketplace: str = "") -> Path:
            folder = cat.asset_dir(a["id"])
            out = ctx.data_dir / "exports" / f"{_slug(a['title'] or a['id'])}_{a['id']}.zip"
            out.parent.mkdir(parents=True, exist_ok=True)
            listing = {"title": a["title"], "description": a["description"], "tags": a["tags"],
                       "price": a["price"], "currency": a["currency"], "kind": a["kind"],
                       "ai_generated": bool(a["ai_generated"]),
                       "generator": (a["source"] or {}).get("provider"),
                       "marketplace": marketplace or None, "exported_at": now()}
            readme = [a["title"] or a["id"], "", a["description"] or "", "",
                      "Files: " + ", ".join(sorted({Path(f).name for f in a["files"]}))]
            if a["ai_generated"]:
                readme += ["", disclosure]
            lic = (a["source"] or {}).get("license") or cfg.get("license_text")
            if lic:
                readme += ["", "License:", str(lic)]
            with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
                for rel in a["files"]:
                    p = folder / rel
                    if p.is_file():
                        z.write(p, rel)
                for rel in a["previews"]:
                    p = folder / rel
                    if p.is_file() and rel not in a["files"]:
                        z.write(p, rel if rel.startswith("previews/") else f"previews/{Path(rel).name}")
                z.writestr("listing.json", json.dumps(listing, indent=2))
                z.writestr("README.txt", "\n".join(readme))
            return out

        @ctx.tool()
        async def export_zip(asset_id: str, marketplace: str = "") -> dict[str, Any]:
            """Build a marketplace-ready zip: model/image files, textures, previews,
            listing.json (title/description/tags/price/AI flag) and README.txt (with the AI
            disclosure and license). For marketplaces without an API the result includes
            step-by-step upload instructions. Free."""
            a = need_asset(asset_id)
            if not a["files"]:
                return {"error": "asset has no files yet"}
            p = build_zip(a, marketplace)
            out: dict[str, Any] = {"zip": str(p), "bytes": p.stat().st_size}
            if marketplace and marketplace not in ("gumroad", "sketchfab"):
                out["manual_upload"] = manual_guide(marketplace)
            if not a["title"] or not a["description"]:
                out["warning"] = "no listing copy yet: call creative_listing_template + set_listing_copy"
            return out

        # ============================================================ tools: selling
        @ctx.tool()
        async def publish(asset_id: str, marketplace: str = "gumroad", price: str = "",
                          live: bool = True) -> dict[str, Any]:
            """List an asset (money guard, kind SALE: needs approval in manual mode).
            gumroad: paid digital product with the zip (price required, module currency).
            sketchfab: free showcase upload of the 3D model (no price). Requires listing copy
            (creative_set_listing_copy). `live`=False creates a draft. Other marketplaces:
            use creative_export_zip and upload manually."""
            a = need_asset(asset_id)
            if marketplace not in ("gumroad", "sketchfab"):
                return {"error": f"no API for {marketplace}", "manual_upload": manual_guide(marketplace)}
            if not a["files"]:
                return {"error": "asset has no files yet"}
            if not a["title"] or not a["description"]:
                return {"error": "write listing copy first (creative_listing_template -> creative_set_listing_copy)"}
            if a["simulated"] and not ctx.dry_run:
                return {"error": "asset contains dry-run placeholders; regenerate it for real"}
            if marketplace == "sketchfab" and a["kind"] != "model3d":
                return {"error": "sketchfab takes 3D models only"}
            price = price or (a["price"] or "")
            if marketplace == "gumroad" and not price:
                return {"error": "gumroad needs a price"}
            if marketplace == "sketchfab":
                price = ""
            if price:
                price = f"{_dec(price, 'price'):f}"
            if not ctx.dry_run and self.market(ctx, marketplace) is None:
                return {"error": f"{MARKET_SECRETS[marketplace]} is not set in .env",
                        **({"hint": GUMROAD_HINT} if marketplace == "gumroad" else {})}
            fee = (cfg.get("listing_fee") or {}).get(marketplace)
            zip_path = build_zip(a, marketplace)
            res = await ctx.run_money_action(
                "publish", {"asset_id": asset_id, "marketplace": marketplace, "price": price,
                            "currency": currency, "live": live, "zip_path": str(zip_path),
                            "listing_fee": str(fee) if fee else None},
                cost=Money(amount=_dec(fee, "listing_fee"), currency=currency) if fee else None,
                counterparty=marketplace,
                summary=f"publish '{a['title']}' on {marketplace}"
                        + (f" for {price} {currency}" if price else " (free showcase)"))
            return {"asset_id": asset_id, **res}

        @ctx.tool()
        async def update_price(listing_id: str, price: str) -> dict[str, Any]:
            """Change a listing's price (money guard, kind SALE). Price in the listing currency."""
            lst = cat.get_listing(listing_id)
            if lst is None:
                return {"error": "no such listing"}
            if lst["marketplace"] == "sketchfab":
                return {"error": "sketchfab listings have no price"}
            p = f"{_dec(price, 'price'):f}"
            return await ctx.run_money_action(
                "update_price", {"listing_id": listing_id, "price": p}, cost=None,
                counterparty=lst["marketplace"],
                summary=f"reprice {lst['marketplace']} listing {lst['external_id']} "
                        f"{lst['price']} -> {p} {lst['currency']}")

        @ctx.tool()
        async def listings(asset_id: str = "", marketplace: str = "") -> list[dict[str, Any]]:
            """Listings created by this module (marketplace, external id, url, price, status)."""
            return cat.listings(asset_id, marketplace)

        @ctx.tool()
        async def record_sale(amount: str, currency: str = "", asset_id: str = "",
                              marketplace: str = "manual", fee: str = "0", ref: str = "",
                              note: str = "") -> dict[str, Any]:
            """Record a sale made outside an API (e.g. CGTrader, Telegram, direct): books
            `amount` (gross) as income and `fee` (platform cut) as a separate fee, so it
            shows in earn_pnl. `ref` = order id: a (marketplace, ref) already recorded is not booked
            again (status failed, "sale already recorded"). Goes through the money guard."""
            gross, f = _dec(amount, "amount"), _dec(fee or 0, "fee")
            if gross == 0:
                return {"error": "amount must be > 0"}
            if asset_id:
                need_asset(asset_id)
            cur = (currency or module_currency).upper()
            return await ctx.run_money_action(
                "record_sale", {"asset_id": asset_id or None, "marketplace": marketplace,
                                "ref": ref or new_id("manual"), "gross": f"{gross:f}",
                                "fee": f"{f:f}", "currency": cur, "note": note},
                cost=None, counterparty=marketplace,
                summary=f"record {marketplace} sale {gross} {cur} (fee {f})")

        async def sync_once(marketplace: str, after: str = "") -> dict[str, Any]:
            m = self.market(ctx, marketplace)
            if m is None:
                return {"error": f"{marketplace}: no API access",
                        **({"hint": GUMROAD_HINT} if marketplace == "gumroad" else {})}
            if not m.supports_sales:
                return {"error": f"{marketplace} has no sales API"}
            last = ctx.store.get(f"sales_sync:{marketplace}")
            sales = await m.list_sales(after or last)
            out = await book_sales(marketplace, sales)
            ctx.store.set(f"sales_sync:{marketplace}", datetime.now(timezone.utc).strftime("%Y-%m-%d"))
            return out

        async def book_sales(marketplace: str, sales: list[Any]) -> dict[str, Any]:
            """Book every new sale of a listing in the catalogue (dedup by marketplace+ref)."""
            booked, skipped, unmatched = [], 0, []
            for s in sales:
                lst = cat.listing_by_external(marketplace, s.external_product_id)
                if lst is None:
                    unmatched.append({"ref": s.ref, "product": s.product_name})
                    continue
                if cat.sale_exists(marketplace, s.ref, ctx.dry_run):
                    skipped += 1
                    continue
                res = await ctx.run_money_action(
                    "record_sale", {"asset_id": lst["asset_id"], "listing_id": lst["id"],
                                    "marketplace": marketplace, "ref": s.ref,
                                    "gross": f"{s.gross:f}", "fee": f"{s.fee:f}",
                                    "currency": s.currency, "ts": s.ts,
                                    "note": s.product_name},
                    cost=None, counterparty=marketplace,
                    summary=f"{marketplace} sale of '{s.product_name}' {s.gross} {s.currency} (fee {s.fee})")
                booked.append({"ref": s.ref, "status": res["status"],
                               "approval_id": res.get("approval_id")})
            return {"marketplace": marketplace, "fetched": len(sales), "booked": booked,
                    "already_recorded": skipped, "not_from_this_module": unmatched}

        @ctx.tool()
        async def sync_sales(marketplace: str = "gumroad", after: str = "") -> dict[str, Any]:
            """Pull sales from the marketplace API (gumroad) and book every new sale of a
            listing created here as income (record_sale money action; fee separately).
            `after` = YYYY-MM-DD (default: since last sync). Sales of other products are
            reported, not booked."""
            return await sync_once(marketplace, after)

        sync_every = float(cfg.get("sync_sales_every_s", 0))
        if sync_every > 0:
            @ctx.background(interval=sync_every, run_at_start=False)
            async def sync_sales_job() -> None:
                if self.market(ctx, "gumroad") is not None:
                    await sync_once("gumroad")

        @ctx.tool()
        async def pnl(asset_id: str = "") -> dict[str, Any]:
            """Costs vs sales per asset (generation spend vs net sales income) plus the
            module ledger P&L. `asset_id` for one asset."""
            assets = [need_asset(asset_id)] if asset_id else cat.list_assets(limit=1000)
            rows = [cat.asset_pnl(a) for a in assets]
            return {"assets": rows, "ledger": ctx.pnl()}

        # ============================================================ tools: research
        async def research_once(query: str, marketplace: str = "gumroad") -> dict[str, Any]:
            m = self.market(ctx, marketplace)
            if m is None:
                return {"error": f"{MARKET_SECRETS.get(marketplace, marketplace)} is not set",
                        **({"hint": GUMROAD_HINT} if marketplace == "gumroad" else {})}
            r = await m.research(query, currency)
            if r is None:
                return {"error": f"{marketplace} has no research API"}
            cat.add_research(r)
            return r

        @ctx.tool()
        async def market_research(query: str, marketplace: str = "gumroad") -> dict[str, Any]:
            """Real market data for a niche query from the marketplace API (Gumroad comps):
            number of paid listings matching the query (supply), price percentiles p25/p50/p75
            and top examples by revenue. Demand is NOT measured by this source. Stored for
            opportunities(). Free."""
            return await research_once(query, marketplace)

        watch = [str(q) for q in cfg.get("watch_queries") or []]
        if watch:
            @ctx.background(interval=float(cfg.get("research_every_s", 21600)))
            async def research_niches() -> None:
                if self.market(ctx, "gumroad") is None:
                    return
                for q in watch:
                    await research_once(q)

        # ============================================================ tools: external
        # Work done through another client tool (e.g. the Gumroad connector in Claude),
        # reported back here so catalogue / ledger / P&L stay complete.
        @ctx.tool()
        async def register_listing(asset_id: str, marketplace: str, external_id: str,
                                   url: str = "", price: str = "", currency: str = "",
                                   status: str = "draft",
                                   via: str = "gumroad_connector") -> dict[str, Any]:
            """Record a listing that was created OUTSIDE this module (e.g. with the Gumroad
            connector: create_draft_product / publish_product) so creative_listings,
            creative_sync_sales / creative_record_sales and creative_pnl know it.
            `external_id` = the marketplace product id (Gumroad: the id list_sales reports as
            product_id), `price` in major units, `status` draft|live. Registering the same
            marketplace+external_id again updates it (e.g. draft -> live after publish_product).

            Not a money action, on purpose: it lists nothing and moves no money, it only
            records state. The real listing is done by the connector, after the user's
            confirmation there. No ledger entry is written; income is booked later
            through the record_sale money action."""
            a = need_asset(asset_id)
            marketplace = marketplace.strip().lower()
            if not marketplace or not external_id.strip():
                return {"error": "marketplace and external_id are required"}
            if status not in LISTING_STATUSES:
                return {"error": f"status must be one of {list(LISTING_STATUSES)}"}
            p = f"{_dec(price, 'price'):f}" if price else None
            cur = (currency or module_currency).upper()
            note = f"registered via {via}"
            lst = cat.listing_by_external(marketplace, external_id)
            if lst is not None and lst["asset_id"] != asset_id:
                return {"error": f"{marketplace} {external_id} is already registered for "
                                 f"asset {lst['asset_id']}"}
            if lst is None:
                lst = cat.add_listing(asset_id, marketplace, external_id, url or None, p, cur,
                                      status, note)
                created = True
            else:
                cat.update_listing(lst["id"], url=url or lst["url"], price=p or lst["price"],
                                   currency=cur, status=status, note=note)
                lst, created = cat.get_listing(lst["id"]), False
            if status == "live":
                cat.update_asset(asset_id, status="listed", price=lst["price"] or a["price"])
            return {"created": created, "listing": lst}

        @ctx.tool()
        async def record_research(query: str, marketplace: str,
                                  listings: list[dict[str, Any]],
                                  total_results: int | None = None) -> dict[str, Any]:
            """Store market research gathered elsewhere (e.g. the Gumroad connector's
            search_products) through the same logic as creative_market_research: supply
            (paid listings), price p25/p50/p75 and top examples; feeds opportunities().
            `listings` = [{title, price (major units), currency, sales?, ratings?, url?}].
            Only paid listings in the module currency are counted. `total_results` = the
            total hit count if the search reports one (otherwise supply = listings given)."""
            if not query.strip() or not marketplace.strip():
                return {"error": "query and marketplace are required"}
            r = research_from_listings(query, marketplace.strip().lower(), listings, currency,
                                       total_results)
            if r["price"]:
                cat.add_research(r)
                r["stored"] = True
            else:
                r["stored"] = False
            return r

        @ctx.tool()
        async def record_sales(marketplace: str, sales: list[dict[str, Any]]) -> dict[str, Any]:
            """Book sales seen elsewhere (e.g. the Gumroad connector's list_sales) as income,
            like creative_sync_sales: each sale of a listing in the catalogue (match by
            product_id = the listing's external_id) goes through the record_sale money
            action, fee separately. Idempotent: a (marketplace, ref) already recorded is
            skipped. `sales` = [{ref (sale id), product_id, amount, fee, currency, ts?,
            product_name?, refunded?}] with amount/fee in major units (or amount_cents/
            fee_cents in minor units). Refunded sales are ignored."""
            marketplace = marketplace.strip().lower()
            parsed, ignored = [], 0
            for raw in sales:
                s = sale_from_dict(raw, module_currency)
                if s is None:
                    ignored += 1
                else:
                    parsed.append(s)
            out = await book_sales(marketplace, parsed)
            return {**out, "fetched": len(sales), "ignored_refunded_or_zero": ignored}

    # ------------------------------------------------------------------ contract
    async def health(self, ctx: ModuleContext) -> dict[str, Any]:
        gens = {n: bool(ctx.secret(k, required=False)) for n, k in SECRET_KEYS.items()}
        image = bool(ctx.secret("CREATIVE_OPENAI_KEY", required=False))
        markets = {n: bool(ctx.secret(k, required=False)) for n, k in MARKET_SECRETS.items()}
        running = len(self.cat.list_jobs(ACTIVE_JOB))
        ok = ctx.dry_run or any(gens.values()) or image
        return {"ok": ok, "generators_3d": gens, "image": image, "marketplaces": markets,
                "blender": self.blender.available(), "running_jobs": running,
                **({} if ok else {"error": "no generation API key set (CREATIVE_MESHY_KEY / CREATIVE_TRIPO_KEY / CREATIVE_OPENAI_KEY)"})}

    async def opportunities(self, ctx: ModuleContext) -> list[Opportunity]:
        """Niches with LOW SUPPLY on Gumroad (real comps data from market_research / the
        watch_queries collector) whose median price covers the generation cost. Demand is not
        measured, so expected_profit is left empty rather than invented."""
        cfg = ctx.config
        max_supply = int(cfg.get("max_supply", 50))
        min_p50 = _dec(cfg.get("min_median_price", "5"), "min_median_price")
        provider = str(cfg.get("default_3d_provider", "meshy"))
        unit = _dec({**DEFAULT_3D_COST, **(cfg.get("cost_per_3d") or {})}.get(provider, "1"), "cost")
        currency = str(cfg.get("currency", "USD")).upper()
        since = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
        out = []
        for r in self.cat.latest_research(since):
            if r["paid_listings"] is None or r["p50"] is None or (r["currency"] or "") != currency:
                continue
            p50 = Decimal(r["p50"])
            if r["paid_listings"] > max_supply or p50 < max(min_p50, unit):
                continue
            out.append(Opportunity(
                id=f"niche:{r['marketplace']}:{r['query']}",
                title=f"Low supply on {r['marketplace']}: '{r['query']}' "
                      f"({r['paid_listings']} paid listings, median {p50} {currency})",
                cost=Money(amount=unit, currency=currency), risk="high",
                action="generate_3d", params={"prompt": r["query"], "provider": provider},
                details={"paid_listings": r["paid_listings"], "price_p25": r["p25"],
                         "price_p50": r["p50"], "price_p75": r["p75"], "examples": r["examples"],
                         "researched_at": r["ts"],
                         "note": "supply and prices are real marketplace data; demand / "
                                 "sell-through is not measured, so no profit estimate"}))
        return out
