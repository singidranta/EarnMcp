"""Fake HTTP backends (no network): Meshy, Tripo, OpenAI images, Gumroad, Sketchfab, CDN."""

from __future__ import annotations

import base64
import io
import json
from typing import Any

import httpx
import pytest
import trimesh
from PIL import Image

from earncore.testing import make_runtime_for_test
from earnmod_creative.module import CreativeModule

KEYS = {
    "CREATIVE_MESHY_KEY": "meshy-secret-key-123",
    "CREATIVE_TRIPO_KEY": "tripo-secret-key-123",
    "CREATIVE_OPENAI_KEY": "openai-secret-key-123",
    "CREATIVE_GUMROAD_TOKEN": "gumroad-secret-tok-123",
    "CREATIVE_SKETCHFAB_TOKEN": "sketchfab-secret-tok-123",
}


def box_glb() -> bytes:
    return trimesh.creation.box().export(file_type="glb")


def png_bytes(w: int = 800, h: int = 600) -> bytes:
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    img.paste((200, 50, 50, 255), (100, 100, 500, 400))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


class FakeAPI:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.meshy_status = "SUCCEEDED"
        self.meshy_polls = 0
        self.gumroad_products: dict[str, dict[str, Any]] = {}
        self.sales: list[dict[str, Any]] = []
        self.comps = {"count": 12, "currency": "usd",
                      "price_cents": {"p25": 900, "p50": 1500, "p75": 2400},
                      "examples": [{"name": "Low poly barrels", "price": "$15", "url": "https://x"}]}

    def bodies(self, host: str, path: str = "") -> list[httpx.Request]:
        return [r for r in self.requests if r.url.host == host and r.url.path.startswith(path)]

    def handler(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        host, path, m = req.url.host, req.url.path, req.method
        # ---- CDN / S3 (must never get auth headers)
        if host == "cdn.example.com":
            if path.endswith(".png"):
                return httpx.Response(200, content=png_bytes(64, 64))
            return httpx.Response(200, content=box_glb())
        if host == "s3.example.com":
            return httpx.Response(200, headers={"ETag": '"etag-1"'})
        # ---- Meshy
        if host == "api.meshy.ai":
            if m == "POST" and path == "/openapi/v2/text-to-3d":
                return httpx.Response(202, json={"id": "mt-1", "result": "mt-1", "status": "PENDING"})
            if m == "POST" and path == "/openapi/v1/image-to-3d":
                return httpx.Response(202, json={"result": "mi-1"})
            if m == "GET" and path in ("/openapi/v2/tasks/mt-1", "/openapi/v1/image-to-3d/mi-1"):
                self.meshy_polls += 1
                if self.meshy_status == "FAILED":
                    return httpx.Response(200, json={"id": "mt-1", "status": "FAILED", "progress": 0,
                                                     "task_error": {"message": "bad prompt"}})
                out = {"model_urls": {"glb": "https://cdn.example.com/m/model.glb",
                                      "obj": "https://cdn.example.com/m/model.obj"},
                       "thumbnail_url": "https://cdn.example.com/m/thumb.png",
                       "texture_urls": [{"base_color": "https://cdn.example.com/m/base.png"}]}
                d = {"id": "mt-1", "status": "SUCCEEDED", "progress": 100, "consumed_credits": 30}
                if path.startswith("/openapi/v2"):
                    d["output"] = out
                else:
                    d.update(out)
                return httpx.Response(200, json=d)
        # ---- Tripo
        if host == "openapi.tripo3d.ai":
            if path == "/v3/files":
                return httpx.Response(200, json={"code": 0, "data": {"file_token": "file_abc"}})
            if path.startswith("/v3/generation/"):
                return httpx.Response(200, json={"code": 0, "data": {"task_id": "tt-1"}})
            if path == "/v3/tasks/tt-1":
                return httpx.Response(200, json={"code": 0, "data": {
                    "task_id": "tt-1", "status": "success", "progress": 100,
                    "output": {"model_url": "https://cdn.example.com/t/out.glb?sig=1",
                               "rendered_image_url": "https://cdn.example.com/t/prev.png"}}})
        # ---- OpenAI images
        if host == "api.openai.com" and path == "/v1/images/generations":
            n = json.loads(req.content)["n"]
            return httpx.Response(200, json={"data": [
                {"b64_json": base64.b64encode(png_bytes()).decode()} for _ in range(n)]})
        # ---- Gumroad
        if host == "api.gumroad.com":
            if path == "/v2/files/presign":
                return httpx.Response(200, json={"success": True, "upload_id": "up1",
                                                 "key": "attachments/u/g/original/x.zip",
                                                 "parts": [{"part_number": 1,
                                                            "presigned_url": "https://s3.example.com/put?p=1"}]})
            if path == "/v2/files/complete":
                return httpx.Response(200, json={"success": True,
                                                 "file_url": "https://s3.example.com/attachments/x.zip"})
            if path == "/v2/products" and m == "POST":
                body = json.loads(req.content)
                pid = f"gp{len(self.gumroad_products) + 1}"
                self.gumroad_products[pid] = body
                return httpx.Response(200, json={"success": True, "product": {
                    "id": pid, "short_url": f"https://gum.co/{pid}", "published": body["published"],
                    "price": body["price"]}})
            if path.startswith("/v2/products/") and m == "PUT":
                body = json.loads(req.content)
                return httpx.Response(200, json={"success": True, "product": {"price": body["price"]}})
            if path == "/v2/products/comps":
                return httpx.Response(200, json={"success": True, "comps": self.comps})
            if path == "/v2/sales":
                return httpx.Response(200, json={"success": True, "sales": self.sales})
        # ---- Sketchfab
        if host == "api.sketchfab.com" and path == "/v3/models":
            return httpx.Response(201, json={"uid": "sf123", "uri": "https://api.sketchfab.com/v3/models/sf123"})
        return httpx.Response(404, json={"message": f"no fake for {m} {req.url}"})


@pytest.fixture
def api() -> FakeAPI:
    return FakeAPI()


@pytest.fixture
def png():
    return png_bytes


@pytest.fixture
def keys(monkeypatch):
    for k, v in KEYS.items():
        monkeypatch.setenv(k, v)
    return KEYS


@pytest.fixture
def make(tmp_path, api):
    def _make(mode: str = "auto", dry_run: bool = False, config: dict | None = None,
              blender_runner: Any = None):
        mod = CreativeModule(transport=httpx.MockTransport(api.handler), blender_runner=blender_runner)
        cfg = {"currency": "USD", **(config or {})}
        return make_runtime_for_test(mod, tmp_path, mode=mode, dry_run=dry_run,
                                     modules={"creative": cfg})
    return _make
