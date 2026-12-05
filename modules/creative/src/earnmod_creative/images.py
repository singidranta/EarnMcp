"""2D: image generation providers and the Telegram sticker-pack helper."""

from __future__ import annotations

import base64
import io
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

import httpx
from PIL import Image

from earnmod_creative.providers3d import ProviderError, _err


@dataclass
class GeneratedImage:
    data: bytes
    ext: str = "png"
    revised_prompt: str | None = None


class ImageGenerator(ABC):
    name: str = ""

    @abstractmethod
    async def generate(self, prompt: str, size: str = "1024x1024", n: int = 1,
                       transparent: bool = False, quality: str | None = None) -> list[GeneratedImage]:
        ...


class OpenAIImageGenerator(ImageGenerator):
    """OpenAI Images API (`POST {base}/v1/images/generations`). Works with any
    OpenAI-compatible endpoint via `base_url`. gpt-image-* models return `b64_json`;
    older ones may return `url`, which is downloaded without our auth header."""

    name = "openai"

    def __init__(self, api_key: str, client: httpx.AsyncClient,
                 base_url: str = "https://api.openai.com/v1", model: str = "gpt-image-1"):
        self._key = api_key
        self.client = client
        self.base_url = base_url.rstrip("/")
        self.model = model

    async def generate(self, prompt: str, size: str = "1024x1024", n: int = 1,
                       transparent: bool = False, quality: str | None = None) -> list[GeneratedImage]:
        body: dict = {"model": self.model, "prompt": prompt, "size": size, "n": n}
        if self.model.startswith("gpt-image"):
            body["output_format"] = "png"
            if transparent:
                body["background"] = "transparent"
            if quality:
                body["quality"] = quality
        else:
            body["response_format"] = "b64_json"
        r = await self.client.post(f"{self.base_url}/images/generations", json=body,
                                   headers={"Authorization": f"Bearer {self._key}"}, timeout=180)
        if r.status_code >= 400:
            raise ProviderError(f"image generation failed: {_err(r)}")
        out: list[GeneratedImage] = []
        for item in r.json().get("data") or []:
            if item.get("b64_json"):
                data = base64.b64decode(item["b64_json"])
            elif item.get("url"):
                d = await self.client.get(item["url"], timeout=120)
                d.raise_for_status()
                data = d.content
            else:
                continue
            out.append(GeneratedImage(data=data, revised_prompt=item.get("revised_prompt")))
        if not out:
            raise ProviderError("image generation returned no images")
        return out


# ---------------------------------------------------------------- Telegram stickers
STICKER_SIDE = 512
STICKER_MAX_BYTES = 512 * 1024  # Telegram static sticker limit


def to_telegram_sticker(src: str | Path, dst_dir: str | Path, fmt: str = "png") -> Path:
    """Resize an image to the Telegram static sticker spec: one side exactly 512 px, the
    other <= 512, transparent background kept, PNG or WEBP, <= 512 KB."""
    fmt = fmt.lower()
    if fmt not in ("png", "webp"):
        raise ValueError("sticker format must be png or webp")
    img = Image.open(src).convert("RGBA")
    bbox = img.getchannel("A").getbbox()
    if bbox:  # trim fully transparent margins so the subject fills the sticker
        img = img.crop(bbox)
    w, h = img.size
    scale = STICKER_SIDE / max(w, h)
    nw, nh = max(1, round(w * scale)), max(1, round(h * scale))
    if max(nw, nh) != STICKER_SIDE:  # guard against rounding
        nw, nh = (STICKER_SIDE, nh) if w >= h else (nw, STICKER_SIDE)
    img = img.resize((nw, nh), Image.LANCZOS)
    dst = Path(dst_dir) / (Path(src).stem + f".{fmt}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    data = b""
    if fmt == "png":  # lossless first, then fewer colours until it fits
        for colors in (None, 256, 128, 64):
            buf = io.BytesIO()
            (img if colors is None else img.quantize(colors=colors)).save(buf, "PNG", optimize=True)
            data = buf.getvalue()
            if len(data) <= STICKER_MAX_BYTES:
                break
    else:
        for quality in (95, 85, 75, 60, 45):
            buf = io.BytesIO()
            img.save(buf, "WEBP", quality=quality, method=6)
            data = buf.getvalue()
            if len(data) <= STICKER_MAX_BYTES:
                break
    if len(data) > STICKER_MAX_BYTES:
        raise ValueError(f"{Path(src).name}: cannot fit sticker under 512 KB")
    dst.write_bytes(data)
    return dst


def check_sticker(path: str | Path) -> dict:
    img = Image.open(path)
    w, h = img.size
    size = Path(path).stat().st_size
    ok = (max(w, h) == STICKER_SIDE and min(w, h) <= STICKER_SIDE and size <= STICKER_MAX_BYTES
          and img.format in ("PNG", "WEBP"))
    return {"file": Path(path).name, "width": w, "height": h, "bytes": size,
            "format": img.format, "ok": ok}
