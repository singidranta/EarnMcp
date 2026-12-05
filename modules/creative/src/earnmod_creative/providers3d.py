"""Text/image -> 3D generation providers ("Forma" backends).

Every provider implements `Generator3D`: `submit()` starts a paid task and returns a
`TaskRef`, `poll()` returns a normalised `TaskStatus`. Downloading results is done by the
module (`download_outputs`) WITHOUT the provider's auth header, because result URLs are
signed CDN links and must never receive our API key.

Only `submit()` spends money; the module calls it exclusively from the `generate_3d`
money action handler.
"""

from __future__ import annotations

import base64
import mimetypes
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

QUEUED, RUNNING, SUCCEEDED, FAILED = "queued", "running", "succeeded", "failed"


class ProviderError(RuntimeError):
    """A provider answered with an error (message never contains the API key)."""


@dataclass
class GenRequest:
    prompt: str | None = None  # text -> 3D
    image_url: str | None = None  # image -> 3D (public URL)
    image_path: str | None = None  # image -> 3D (local file)
    texture: bool = True
    pbr: bool = True
    target_polycount: int | None = None
    options: dict[str, Any] = field(default_factory=dict)  # provider specific extras

    @property
    def mode(self) -> str:
        return "image" if (self.image_url or self.image_path) else "text"

    def validate(self) -> None:
        if not self.prompt and not (self.image_url or self.image_path):
            raise ValueError("give a prompt (text->3D) or an image_url/image_path (image->3D)")
        if self.image_path and not Path(self.image_path).is_file():
            raise ValueError(f"image not found: {self.image_path}")


@dataclass
class TaskRef:
    provider: str
    task_id: str
    kind: str  # text | image

    def as_dict(self) -> dict[str, str]:
        return {"provider": self.provider, "task_id": self.task_id, "kind": self.kind}


@dataclass
class TaskStatus:
    status: str  # queued | running | succeeded | failed
    progress: int = 0
    model_urls: dict[str, str] = field(default_factory=dict)  # format -> url
    preview_url: str | None = None
    texture_urls: dict[str, str] = field(default_factory=dict)  # name -> url
    error: str | None = None
    raw_cost: Any = None  # provider-native cost info (e.g. Meshy consumed_credits)

    @property
    def done(self) -> bool:
        return self.status in (SUCCEEDED, FAILED)


def _err(resp: httpx.Response) -> str:
    try:
        body = resp.json()
        msg = body.get("message") or body.get("error") or body
    except Exception:  # noqa: BLE001
        msg = resp.text[:300]
    return f"HTTP {resp.status_code}: {msg}"


def image_data_uri(path: str) -> str:
    mime = mimetypes.guess_type(path)[0] or "image/png"
    return f"data:{mime};base64," + base64.b64encode(Path(path).read_bytes()).decode()


class Generator3D(ABC):
    name: str = ""
    supports_image: bool = True

    def __init__(self, api_key: str, client: httpx.AsyncClient, base_url: str | None = None,
                 model: str | None = None):
        self._key = api_key
        self.client = client
        if base_url:
            self.base_url = base_url.rstrip("/")
        if model:
            self.model = model

    def _auth(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._key}"}

    @abstractmethod
    async def submit(self, req: GenRequest) -> TaskRef: ...

    @abstractmethod
    async def poll(self, ref: TaskRef) -> TaskStatus: ...


# --------------------------------------------------------------------------- Meshy
class MeshyGenerator(Generator3D):
    """Meshy API (docs.meshy.ai). Text->3D: POST /openapi/v2/text-to-3d (one call,
    `should_texture`), read via GET /openapi/v2/tasks/{id}. Image->3D:
    POST /openapi/v1/image-to-3d (URL or data URI), read via GET /openapi/v1/image-to-3d/{id}."""

    name = "meshy"
    base_url = "https://api.meshy.ai"
    model = "latest"
    texture_model = "meshy-7"
    STATUS = {"PENDING": QUEUED, "IN_PROGRESS": RUNNING, "SUCCEEDED": SUCCEEDED,
              "FAILED": FAILED, "CANCELED": FAILED, "EXPIRED": FAILED}

    async def submit(self, req: GenRequest) -> TaskRef:
        req.validate()
        body: dict[str, Any] = {"ai_model": self.model, "should_texture": req.texture}
        if req.texture:
            body["enable_pbr"] = req.pbr
        if req.target_polycount:
            body["target_polycount"] = int(req.target_polycount)
            body["should_remesh"] = True
        if req.mode == "text":
            body["prompt"] = req.prompt[:800]  # API limit
            if req.texture:
                body["texture_model"] = req.options.get("texture_model", self.texture_model)
            path = "/openapi/v2/text-to-3d"
        else:
            body["image_url"] = req.image_url or image_data_uri(req.image_path)  # type: ignore[arg-type]
            path = "/openapi/v1/image-to-3d"
        body.update({k: v for k, v in req.options.items() if k != "texture_model"})
        r = await self.client.post(self.base_url + path, json=body, headers=self._auth())
        if r.status_code >= 400:
            raise ProviderError(f"meshy submit failed: {_err(r)}")
        data = r.json()
        task_id = data.get("id") or data.get("result")
        if not task_id:
            raise ProviderError("meshy submit: no task id in response")
        return TaskRef(self.name, str(task_id), req.mode)

    async def poll(self, ref: TaskRef) -> TaskStatus:
        path = (f"/openapi/v2/tasks/{ref.task_id}" if ref.kind == "text"
                else f"/openapi/v1/image-to-3d/{ref.task_id}")
        r = await self.client.get(self.base_url + path, headers=self._auth())
        if r.status_code >= 400:
            raise ProviderError(f"meshy poll failed: {_err(r)}")
        d = r.json()
        out = d.get("output") or d  # v2 tasks keep results under `output`, v1 at top level
        st = TaskStatus(status=self.STATUS.get(str(d.get("status", "")).upper(), RUNNING),
                        progress=int(d.get("progress") or 0),
                        raw_cost={"consumed_credits": d.get("consumed_credits")})
        st.model_urls = {k: v for k, v in (out.get("model_urls") or {}).items()
                         if isinstance(v, str) and v and k != "pre_remeshed_glb"}
        st.preview_url = out.get("thumbnail_url")
        tex = (out.get("texture_urls") or [{}])
        if tex and isinstance(tex[0], dict):
            st.texture_urls = {k: v for k, v in tex[0].items() if isinstance(v, str) and v}
        if st.status == FAILED:
            err = d.get("task_error") or {}
            st.error = (err.get("message") if isinstance(err, dict) else str(err)) or "task failed"
        return st


# --------------------------------------------------------------------------- Tripo
class TripoGenerator(Generator3D):
    """Tripo API v3 (developers.tripo3d.ai). POST /v3/generation/text-to-model or
    /v3/generation/image-to-model (input = URL or file_token from POST /v3/files),
    GET /v3/tasks/{id} -> data.status / data.output.model_url."""

    name = "tripo"
    base_url = "https://openapi.tripo3d.ai"
    model = "v3.1-20260211"
    STATUS = {"queued": QUEUED, "running": RUNNING, "success": SUCCEEDED, "failed": FAILED,
              "cancelled": FAILED, "banned": FAILED, "expired": FAILED, "unknown": RUNNING}

    def _check(self, r: httpx.Response, what: str) -> dict[str, Any]:
        if r.status_code >= 400:
            raise ProviderError(f"tripo {what} failed: {_err(r)}")
        body = r.json()
        if body.get("code", 0) != 0:
            raise ProviderError(f"tripo {what} failed: code {body.get('code')}: {body.get('message')}")
        return body.get("data") or {}

    async def upload_image(self, path: str) -> str:
        mime = mimetypes.guess_type(path)[0] or "image/png"
        files = {"file": (Path(path).name, Path(path).read_bytes(), mime)}
        r = await self.client.post(f"{self.base_url}/v3/files", files=files, headers=self._auth())
        token = self._check(r, "upload").get("file_token")
        if not token:
            raise ProviderError("tripo upload: no file_token")
        return str(token)

    async def submit(self, req: GenRequest) -> TaskRef:
        req.validate()
        body: dict[str, Any] = {"model": self.model, "texture": req.texture or req.pbr,
                                "pbr": req.pbr}
        if req.target_polycount:
            body["face_limit"] = int(req.target_polycount)
        if req.mode == "text":
            body["prompt"] = req.prompt
            path = "/v3/generation/text-to-model"
        else:
            body["input"] = req.image_url or await self.upload_image(req.image_path)  # type: ignore[arg-type]
            path = "/v3/generation/image-to-model"
        body.update(req.options)
        r = await self.client.post(self.base_url + path, json=body, headers=self._auth())
        task_id = self._check(r, "submit").get("task_id")
        if not task_id:
            raise ProviderError("tripo submit: no task_id")
        return TaskRef(self.name, str(task_id), req.mode)

    async def poll(self, ref: TaskRef) -> TaskStatus:
        r = await self.client.get(f"{self.base_url}/v3/tasks/{ref.task_id}", headers=self._auth())
        d = self._check(r, "poll")
        out = d.get("output") or {}
        st = TaskStatus(status=self.STATUS.get(str(d.get("status", "")).lower(), RUNNING),
                        progress=int(d.get("progress") or 0))
        url = out.get("model_url") or out.get("pbr_model") or out.get("model")
        if url:
            st.model_urls = {url_ext(url, "glb"): url}
        st.preview_url = out.get("rendered_image_url") or out.get("rendered_image")
        if st.status == FAILED:
            st.error = f"task {d.get('status')}"
        return st


def url_ext(url: str, default: str) -> str:
    suffix = Path(urlparse(url).path).suffix.lower().lstrip(".")
    return suffix if suffix in {"glb", "gltf", "fbx", "obj", "usdz", "stl", "zip"} else default


PROVIDERS: dict[str, type[Generator3D]] = {"meshy": MeshyGenerator, "tripo": TripoGenerator}
SECRET_KEYS = {"meshy": "CREATIVE_MESHY_KEY", "tripo": "CREATIVE_TRIPO_KEY"}
