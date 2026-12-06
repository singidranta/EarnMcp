# creative — digital goods (3D models built in Blender, images, sticker packs)

Turns a niche/brief into sellable assets, keeps a catalogue with costs vs sales, publishes
where a real API exists, and books income into `earn_pnl`. 3D models are **built locally in
Blender** from a Python (bpy) build script Claude writes: no paid 3D API, no API key.

Pipeline, one call: `produce(title, script=<bpy code>, description, tags, price)` = build →
Blender cleanup/recenter/scale/export → quality check → turntable previews + one contact sheet →
listing copy → zip. Fix the script and call again until `quality.passes`; then `publish`
(Gumroad / Sketchfab, guarded) or upload the zip by hand → `sync_sales` / `record_sale` → `pnl`.
The single-step tools below stay available for special cases.

## Tools (`creative_*`)
| tool | what | money |
|---|---|---|
| `capabilities` | Blender (version / how to install), image key, marketplaces | – |
| `produce` | **the whole 3D pipeline in one call** (build script → export → quality → previews → copy → zip) | – |
| `create_brief`, `list_briefs` | production briefs (niche, kind, count, style, target price) | – |
| `generate_image` | OpenAI Images API (or any OpenAI-compatible endpoint) | **FEE** `generate_image` |
| `make_sticker_pack` | Telegram static sticker spec: one side 512 px, PNG/WEBP ≤ 512 KB | – |
| `import_asset` | files/folders made outside (Blender script, ElevenLabs, hand work) → 3D/image asset with provenance + AI flag | – |
| `blender_build` | only the build step: run a bpy script (`script` text or `script_path`) headless, import its output | – |
| `inspect_model` | poly count, bounds, watertight, textured (trimesh, no Blender) | – |
| `convert_model` | glb/gltf/obj/stl/ply/off via trimesh; fbx/usdz/blend via Blender | – |
| `blender_process` | headless Blender: cleanup, decimate, recenter, scale, multi-format export | – |
| `render_previews` | turntable PNGs: Blender (Eevee) if installed, else built-in flat shader | – |
| `list_assets`, `get_asset` | catalogue (files, previews, cost, price, listings, sales, P&L) | – |
| `listing_template` | structured fields + facts + rules + AI disclosure for you to fill | – |
| `set_listing_copy` | save title/description/tags/price; appends AI disclosure + `ai-generated` tag | – |
| `export_zip` | zip with files, previews, `listing.json`, `README.txt` (+ manual upload steps) | – |
| `publish` | Gumroad (paid product with the zip) / Sketchfab (free showcase) | **SALE** `publish` |
| `update_price` | reprice a Gumroad listing | **SALE** `update_price` |
| `listings` | listings made by this module | – |
| `sync_sales` | pull Gumroad sales, book new ones for our listings | **OTHER** `record_sale` |
| `record_sale` | book a sale made elsewhere (gross income + fee separately) | **OTHER** `record_sale` |
| `pnl` | per-asset cost vs net sales + module ledger | – |
| `market_research` | Gumroad comps: paid listings count + price p25/p50/p75 for a query | – |
| `register_listing` | record a listing made outside the module (e.g. Gumroad connector in Claude); draft -> live by re-registering | – (records state only) |
| `record_research` | store research from listings found elsewhere (connector `search_products`): supply + p25/p50/p75, feeds opportunities | – |
| `record_sales` | book sales seen elsewhere (connector `list_sales`) for registered listings, dedup by (marketplace, ref) | **OTHER** `record_sale` |

Money actions: `generate_image` (FEE, cost = configured estimate),
`publish`, `update_price` (SALE, cost = optional listing fee), `record_sale` (OTHER, cost None,
positive ledger entry + fee entry). All have `simulate=` handlers: in dry run images are a
placeholder PNG; assets built from placeholders are flagged `simulated` and cannot be published
for real. Building 3D models in Blender is local and free, so it is not a money action.

## Images
`CREATIVE_OPENAI_KEY` (optional): `POST {image_base_url}/images/generations`, `gpt-image-1` by
default (transparent backgrounds supported).

## Quality gate (`produce`)
Deterministic checks on the built model: no geometry, fewer than `min_faces` (12), more than
`max_faces` (200 000: decimate), a flat/degenerate dimension → **issues** (no zip until fixed);
odd scale, open edges (an issue with `require_watertight = true`, for 3D printing), inconsistent
winding → **warnings**. Look at `previews_sheet` (one image with every turntable frame).

## Blender (needed for 3D)
Detected from `blender_path` or `PATH`. Runs `blender -b --factory-startup --python
blender_script.py -- job.json` with a timeout; the script imports glb/gltf/fbx/obj/stl/ply/usd,
merges by distance, deletes loose geometry, fixes normals, decimates, recenters (bottom-centre at
origin), scales, exports glb/gltf/fbx/obj/stl/ply/usdz/blend and renders transparent turntables.
Targets Blender 4.x. Without Blender no new model can be built (`produce` says how to install
it); `inspect_model`, `convert_model` (non-fbx/usdz) and built-in previews of existing/imported
models are pure Python.

## Marketplaces
| marketplace | how | price/sales via API |
|---|---|---|
| Gumroad (`CREATIVE_GUMROAD_TOKEN`, scopes `edit_products`, `view_sales`) | `POST /v2/files/presign` → S3 parts → `/v2/files/complete` → `POST /v2/products` with the zip, tags, price | yes: `PUT /v2/products/:id`, `GET /v2/sales`, comps |
| Sketchfab (`CREATIVE_SKETCHFAB_TOKEN`) | `POST /v3/models` (model file) as a free showcase that links buyers to paid listings; tag `createdwithai` added | no: the Sketchfab Store closed (paid sales moved to Fab, which has no publishing API) |
| CGTrader, TurboSquid, Fab, itch.io, Etsy | `export_zip` + upload by hand (instructions in the tool result) | record sales with `record_sale` |
| Telegram sticker packs | `make_sticker_pack` → @Stickers `/newpack` | – |

Without `CREATIVE_GUMROAD_TOKEN` but with the official Gumroad connector in Claude:
`export_zip` → connector `create_draft_product` + `add_file` + `add_cover` → user confirms →
`publish_product` → `register_listing`; research via `search_products` → `record_research`;
sales via `list_sales` → `record_sales`. `capabilities`, `publish`, `market_research` and
`sync_sales` return this as a `hint` when the token is missing. `register_listing` is not a
money action: the connector does the listing (with the user's confirmation); the module only
records it, and income still goes through `record_sale`.

AI disclosure: AI-generated assets always get the `ai_disclosure` sentence in the description and
README, the `ai-generated` tag, and the platform's own AI tag where we know it (Sketchfab
`createdwithai`). On manual platforms tick their "made with AI" flag; some platforms restrict
AI-generated assets — check their current policy before uploading.
Imported assets carry their own flag (`import_asset` `source`/`ai_generated`): hand-made and
procedural (code-built) models get no AI disclosure or AI tags; AI imports (ElevenLabs, ...) do.

## Importing outside work
`import_asset` copies files/folders made elsewhere (own Blender script, another AI tool, hand
work) into `data/creative/assets/<id>/` with provenance (`source`, `ai_generated`, origin, license,
notes) and status `ready`, so the whole pipeline works on them. Only regular files with model /
texture / image / doc extensions are taken; symlinks are never followed; size limits apply. With
only `.blend`/`.fbx` and Blender installed a `blender/model.glb` is made for inspect/previews.
`produce` / `blender_build` run the build script headless (`-- <out_dir>`, write results there)
and import the output; the script is kept in the asset's `provenance/` folder.

## Opportunities
`opportunities()` only uses real Gumroad comps (from `market_research` or the `watch_queries`
collector, last 7 days): a niche is returned when paid listings ≤ `max_supply` and the median
price ≥ `min_median_price`; the action is `produce` (built locally, no cost). Demand is not measured by any available
source, so `expected_profit` stays empty instead of an invented number. No data → no items.

## Config (`[modules.creative]`)
`currency` (USD), `cost_per_image` ("0.08"), `image_model`, `image_base_url`, `blender_path`,
`blender_timeout_s` (900), `min_faces` (12), `max_faces` (200000), `require_watertight` (false),
`max_download_mb` (500, import size default), `listing_fee` ({}), `ai_disclosure`, `license_text`, `watch_queries` ([]),
`research_every_s` (21600), `max_supply` (50), `min_median_price` ("5"),
`sync_sales_every_s` (0 = off; in manual mode each new sale is an approval),
`import_max_mb` (= `max_download_mb`, per file), `import_max_total_mb` (2000),
`allow_blender_build` (true: `produce`/`blender_build` run the build script inside Blender; false =
only import models made elsewhere).

## Risks / limits
- Image generation cost is booked as the configured **estimate**.
- Gumroad covers/thumbnails are not uploaded (the API only takes covers from public URLs): add
  one in the dashboard. Products are created live unless `live=False`.
- Built-in previews are flat-shaded silhouettes without textures; install Blender for real renders.
- Provider/marketplace APIs change: every adapter is isolated (`images.py`,
  `marketplaces.py`) so breakage stays local. Tests run against recorded-style fakes only.
