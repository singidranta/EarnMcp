# creative — digital goods ("Forma": AI 3D modelling, images, sticker packs)

Turns a niche/brief into sellable assets, keeps a catalogue with costs vs sales, publishes
where a real API exists, and books income into `earn_pnl`.

Pipeline: `create_brief` → `generate_3d` / `generate_image` (paid, money guard) → background
poller downloads results → `inspect_model` / `blender_process` / `convert_model` /
`render_previews` → `listing_template` → **you write the copy** → `set_listing_copy` →
`export_zip` (manual marketplaces) or `publish` (Gumroad / Sketchfab) → `sync_sales` /
`record_sale` → `pnl`.

## Tools (`creative_*`)
| tool | what | money |
|---|---|---|
| `capabilities` | providers (key set?), cost estimates, Blender, marketplaces | – |
| `create_brief`, `list_briefs` | production briefs (niche, kind, count, style, target price) | – |
| `generate_3d` | text→3D (`prompt`) or image→3D (`image_path`/`image_url`), Meshy or Tripo | **FEE** `generate_3d` |
| `jobs`, `poll_jobs` | job status; download finished tasks into `data/creative/assets/<id>/` | – |
| `generate_image` | OpenAI Images API (or any OpenAI-compatible endpoint) | **FEE** `generate_image` |
| `make_sticker_pack` | Telegram static sticker spec: one side 512 px, PNG/WEBP ≤ 512 KB | – |
| `import_asset` | files/folders made outside (Blender script, ElevenLabs, hand work) → 3D/image asset with provenance + AI flag | – |
| `blender_build` | run your Blender build script headless, import its output (opt-in `allow_blender_build`) | – |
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

Money actions: `generate_3d`, `generate_image` (FEE, cost = configured estimate),
`publish`, `update_price` (SALE, cost = optional listing fee), `record_sale` (OTHER, cost None,
positive ledger entry + fee entry), `generation_refund` (OTHER: Meshy refunds failed tasks, the
estimate is booked back). All have `simulate=` handlers: in dry run 3D generation produces a
placeholder icosphere and images a placeholder PNG so the rest of the pipeline can be exercised;
assets built from placeholders are flagged `simulated` and cannot be published for real.

## Providers (researched December 2026)
- **Meshy** (`CREATIVE_MESHY_KEY`): `POST /openapi/v2/text-to-3d` (one call, `should_texture` +
  `texture_model`), polled via `GET /openapi/v2/tasks/{id}`; image→3D `POST /openapi/v1/image-to-3d`
  (URL or base64 data URI). Outputs glb/fbx/obj/usdz/stl + PBR textures + thumbnail.
- **Tripo** (`CREATIVE_TRIPO_KEY`): `POST /v3/generation/text-to-model` | `image-to-model`
  (input = URL or `file_token` from `POST /v3/files`), `GET /v3/tasks/{id}` → `output.model_url`
  (glb) + `rendered_image_url`. Other formats via `convert_model`/Blender.
- **Images** (`CREATIVE_OPENAI_KEY`): `POST {image_base_url}/images/generations`, `gpt-image-1` by
  default (transparent backgrounds supported).
Result URLs are signed CDN links: they are downloaded without any auth header (keys never leave
for third-party hosts). Downloads are https-only and capped by `max_download_mb`.

## Blender (optional)
Detected from `blender_path` or `PATH`. Runs `blender -b --factory-startup --python
blender_script.py -- job.json` with a timeout; the script imports glb/gltf/fbx/obj/stl/ply/usd,
merges by distance, deletes loose geometry, fixes normals, decimates, recenters (bottom-centre at
origin), scales, exports glb/gltf/fbx/obj/stl/ply/usdz/blend and renders transparent turntables.
Targets Blender 4.x. Without Blender every tool still works or says clearly that it is unavailable;
`inspect_model`, `convert_model` (non-fbx/usdz) and built-in previews are pure Python.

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
procedural (code-built) models get no AI disclosure or AI tags; AI imports (ElevenLabs, Meshy...) do.

## Importing outside work
`import_asset` copies files/folders made elsewhere (own Blender script, another AI tool, hand
work) into `data/creative/assets/<id>/` with provenance (`source`, `ai_generated`, origin, license,
notes) and status `ready`, so the whole pipeline works on them. Only regular files with model /
texture / image / doc extensions are taken; symlinks are never followed; size limits apply. With
only `.blend`/`.fbx` and Blender installed a `blender/model.glb` is made for inspect/previews.
`blender_build` (opt-in) runs your build script headless (`-- <out_dir>`, write results there) and
imports the output; the script is kept in the asset's `provenance/` folder.

## Opportunities
`opportunities()` only uses real Gumroad comps (from `market_research` or the `watch_queries`
collector, last 7 days): a niche is returned when paid listings ≤ `max_supply` and the median
price ≥ max(`min_median_price`, generation cost). Demand is not measured by any available
source, so `expected_profit` stays empty instead of an invented number. No data → no items.

## Config (`[modules.creative]`)
`currency` (USD), `default_3d_provider` (meshy), `cost_per_3d` ({meshy="0.60", tripo="0.30"}),
`cost_per_image` ("0.08"), `meshy_model`, `tripo_model`, `meshy_base_url`, `tripo_base_url`,
`image_model`, `image_base_url`, `blender_path`, `blender_timeout_s` (900), `poll_every_s` (20),
`max_download_mb` (500), `listing_fee` ({}), `ai_disclosure`, `license_text`, `watch_queries` ([]),
`research_every_s` (21600), `max_supply` (50), `min_median_price` ("5"),
`sync_sales_every_s` (0 = off; in manual mode each new sale is an approval),
`import_max_mb` (= `max_download_mb`, per file), `import_max_total_mb` (2000),
`allow_blender_build` (false: `blender_build` runs arbitrary Python inside Blender).

## Risks / limits
- Generation cost is booked as the configured **estimate** (providers bill credits); Meshy's
  `consumed_credits` is stored on the job for reconciliation.
- Gumroad covers/thumbnails are not uploaded (the API only takes covers from public URLs): add
  one in the dashboard. Products are created live unless `live=False`.
- Built-in previews are flat-shaded silhouettes without textures; install Blender for real renders.
- Provider/marketplace APIs change: every adapter is isolated (`providers3d.py`, `images.py`,
  `marketplaces.py`) so breakage stays local. Tests run against recorded-style fakes only.
