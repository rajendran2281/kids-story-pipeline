"""Bright cartoon illustrations with free, open-source Stable Diffusion via
Hugging Face diffusers. Runs locally; GPU strongly recommended (auto-detected).

If diffusers/torch are not installed (or IMAGES_ENABLED=false), deterministic
placeholder art is generated with a pure-stdlib PNG writer so the rest of the
pipeline can be exercised offline. Pillow (in requirements.txt) is used when
available to produce the KDP JPEG cover.
"""
import logging
import struct
import zlib
from pathlib import Path

log = logging.getLogger("images")

STYLE = ("bright cartoon illustration, bold clean outlines, vivid saturated colors, "
         "cheerful children's book style, expressive faces, dynamic composition, "
         "soft simple background")
COVER_SIZE = (832, 1344)     # portrait, ratio ~1.6:1 height:width (SDXL models)
COVER_SIZE_TURBO = (512, 832)  # sd-turbo is 512-based; same portrait ratio
KDP_COVER_SIZE = (1600, 2560)  # KDP ideal ebook cover: 1600 wide x 2560 TALL
INTERIOR_SIZE = (1024, 1024)
INTERIOR_SIZE_TURBO = (512, 512)


class Illustrator:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.enabled = cfg["images"]["enabled"]
        self._pipe = None
        self._turbo = False
        if self.enabled:
            try:
                import torch
                from diffusers import (StableDiffusionPipeline,
                                        StableDiffusionXLPipeline)
                model_id = cfg["images"]["model_id"]
                # pick the right pipeline class for the model family
                # (SDXL vs SD / sd-turbo / sdxl-turbo)
                if "xl" in model_id.lower():
                    pipe_cls = StableDiffusionXLPipeline
                else:
                    pipe_cls = StableDiffusionPipeline
                self._turbo = "turbo" in model_id.lower()
                device = cfg["images"]["device"]
                if device == "auto":
                    device = "cuda" if torch.cuda.is_available() else "cpu"
                log.info("loading %s on %s (first run downloads the model)",
                         model_id, device)
                dtype = torch.float16 if device == "cuda" else torch.float32
                pipe = pipe_cls.from_pretrained(model_id, torch_dtype=dtype,
                                                use_safetensors=True)
                pipe = pipe.to(device)
                if device == "cpu":
                    pipe.enable_attention_slicing()
                self._pipe = pipe
            except Exception as e:
                log.warning("diffusers unavailable (%s); using placeholder art", e)
                self.enabled = False

    def generate(self, prompt: str, out_path, kind: str = "interior") -> str:
        """Generate one image. kind is 'cover' or 'interior'."""
        out_path = str(out_path)
        if self._pipe is not None:
            if kind == "cover":
                # KDP requires a PORTRAIT cover (height >= 1.6x width)
                size = COVER_SIZE_TURBO if self._turbo else COVER_SIZE
            else:
                size = INTERIOR_SIZE_TURBO if self._turbo else INTERIOR_SIZE
            full = f"{STYLE}. Scene: {prompt}. No text in image."
            steps = self.cfg["images"]["steps"]
            guidance = self.cfg["images"]["guidance"]
            negative = self.cfg["images"]["negative_prompt"]
            if self._turbo:
                # turbo models need low steps and guidance_scale=0.0
                # (they are distilled; CFG must be off)
                steps = min(steps, 4)
                guidance = 0.0
                negative = None
            image = self._pipe(
                prompt=full,
                negative_prompt=negative,
                width=size[0], height=size[1],
                num_inference_steps=steps,
                guidance_scale=guidance,
            ).images[0]
            image.save(out_path)
        else:
            _placeholder(prompt, out_path, kind)
        return out_path


def make_kdp_cover(source_png: str, out_path: str) -> tuple[str, str]:
    """Produce the KDP cover: 1600x2560 portrait, RGB, <50MB.

    Returns (path, mime). With Pillow installed (production server) this is a
    JPEG resized from the generated PNG. Without Pillow (offline testing) a
    placeholder PNG at the exact KDP dimensions is written instead.
    """
    try:
        from PIL import Image
        img = Image.open(source_png).convert("RGB")
        img = img.resize(KDP_COVER_SIZE, Image.LANCZOS)
        img.save(out_path, "JPEG", quality=92)
        return out_path, "image/jpeg"
    except ImportError:
        out_path = str(Path(out_path).with_suffix(".png"))
        _placeholder("KDP cover (convert to JPEG with Pillow on the server)",
                     out_path, "cover", KDP_COVER_SIZE)
        return out_path, "image/png"


def to_jpeg(source: str, out_path: str, quality: int = 85) -> tuple[str, str]:
    """Convert an illustration to JPEG so the EPUB stays small: Amazon deducts
    a delivery cost (about $0.15/MB on Amazon.com) from the 70% royalty.
    Returns (path, mime). Falls back to PNG if Pillow is unavailable."""
    try:
        from PIL import Image
        img = Image.open(source).convert("RGB")
        img.save(out_path, "JPEG", quality=quality, optimize=True)
        return out_path, "image/jpeg"
    except ImportError:
        return source, "image/png"


def image_size(path: str) -> tuple[int, int]:
    """Read image dimensions straight from the PNG/JPEG header (stdlib only)."""
    data = Path(path).read_bytes()[:65536]
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        w, h = struct.unpack(">II", data[16:24])
        return w, h
    # JPEG: walk the segments to a frame header
    i = 2
    while i < len(data) - 9:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            h, w = struct.unpack(">HH", data[i + 5:i + 9])
            return w, h
        seg_len = struct.unpack(">H", data[i + 2:i + 4])[0]
        i += 2 + seg_len
    raise ValueError(f"cannot read dimensions of {path}")


def _placeholder(prompt: str, out_path: str, kind: str,
                 size: tuple[int, int] | None = None) -> None:
    """Deterministic placeholder art (pure stdlib PNG) for offline/testing runs."""
    size = size or (COVER_SIZE if kind == "cover" else INTERIOR_SIZE)
    h = hash(prompt) & 0xFFFFFF
    base = ((h >> 16) & 255, (h >> 8) & 255, h & 255)

    def pixel(x: int, y: int) -> tuple[int, int, int]:
        band = (x // max(1, size[0] // 6))
        shift = (band * 30 - 60)
        c = tuple(max(0, min(255, v + shift)) for v in base)
        if y > size[1] - 60:
            return (250, 250, 250)
        return c

    write_png(out_path, size[0], size[1], pixel)


def write_png(path: str, width: int, height: int, pixel_fn) -> None:
    """Minimal RGB PNG writer (stdlib zlib/struct) - enough for placeholder art."""
    rows = bytearray()
    for y in range(height):
        rows.append(0)  # filter type 0
        for x in range(width):
            rows.extend(pixel_fn(x, y))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data +
                struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)  # 8-bit RGB
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n")
        f.write(chunk(b"IHDR", ihdr))
        f.write(chunk(b"IDAT", zlib.compress(bytes(rows), 6)))
        f.write(chunk(b"IEND", b""))
