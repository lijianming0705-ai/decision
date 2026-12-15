"""Build web and favicon logo derivatives for Decision from the raw generated mark.

Usage:
    .venv/Scripts/python.exe scripts/build_logo_assets.py
    .venv/Scripts/python.exe scripts/build_logo_assets.py --update-provenance
    .venv/Scripts/python.exe scripts/build_logo_assets.py --regenerate-gemini
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
from typing import Any

import httpx
from PIL import Image

ROOT_DIR = Path(__file__).resolve().parent.parent
RAW_LOGO_PATH = ROOT_DIR / "static" / "assets" / "decision-logo-raw.png"
LOGO_256_PATH = ROOT_DIR / "static" / "assets" / "decision-logo.png"
LOGO_64_PATH = ROOT_DIR / "static" / "assets" / "decision-logo-64.png"
FAVICON_32_PATH = ROOT_DIR / "static" / "favicon-32x32.png"
APPLE_TOUCH_PATH = ROOT_DIR / "static" / "apple-touch-icon.png"
FAVICON_ICO_PATH = ROOT_DIR / "static" / "favicon.ico"
PROVENANCE_JSON_PATH = ROOT_DIR / "static" / "assets" / "logo-provenance.json"

DEFAULT_PROMPT = (
    "Ultra-clean flat 2D vector app icon logo mark for Decision, inspired by minimalist "
    "Swiss and Tesla geometric precision. Centered bold monogram symbol: a crisp solid "
    "obsidian black (#171A20) geometric prism diamond frame open on one side, enclosing a "
    "clean electric blue (#3E6AE1) upward branching node and dot. Strictly 2D flat solid "
    "colors (#171A20 and #3E6AE1 only), thick uniform geometric strokes, zero 3D bevels, "
    "zero shadows, zero gradients, zero textures, zero text, centered with generous margin, "
    "crystal clear silhouette at 28px and 32px icon sizes, isolated on pure solid white background."
)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def clean_and_crop_mark(raw_img: Image.Image) -> Image.Image:
    """Normalize RGBA, drop faint background noise, and crop tightly around the mark."""
    rgba = raw_img.convert("RGBA")
    r, g, b, a = rgba.split()
    cleaned_alpha = a.point(lambda v: 0 if v <= 12 else v)
    rgba = Image.merge("RGBA", (r, g, b, cleaned_alpha))
    bbox = cleaned_alpha.point(lambda v: 255 if v > 16 else 0).getbbox()
    if bbox:
        rgba = rgba.crop(bbox)
    return rgba


def fit_centered_square(
    mark: Image.Image,
    size: int,
    padding_ratio: float = 0.08,
    background: tuple[int, int, int, int] = (0, 0, 0, 0),
) -> Image.Image:
    """Resize `mark` cleanly into a `size x size` canvas with uniform padding."""
    canvas = Image.new("RGBA", (size, size), background)
    inner = max(1, round(size * (1.0 - 2.0 * padding_ratio)))
    scale = min(inner / mark.width, inner / mark.height)
    target_w = max(1, round(mark.width * scale))
    target_h = max(1, round(mark.height * scale))
    resized = mark.resize((target_w, target_h), Image.Resampling.LANCZOS)
    offset_x = (size - target_w) // 2
    offset_y = (size - target_h) // 2
    canvas.paste(resized, (offset_x, offset_y), resized)
    return canvas


def regenerate_raw_with_gemini(prompt: str = DEFAULT_PROMPT) -> Path:
    """Optional CLI regeneration using Gemini Image API when GEMINI_API_KEY is set."""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError(
            "GEMINI_API_KEY is not set. Set GEMINI_API_KEY before running --regenerate-gemini."
        )

    model = os.environ.get("GEMINI_IMAGE_MODEL", "gemini-2.5-flash-image").strip()
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    )
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseModalities": ["IMAGE"]},
    }
    resp = httpx.post(
        url,
        headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
        json=payload,
        timeout=90.0,
    )
    resp.raise_for_status()
    data = resp.json()

    image_bytes: bytes | None = None
    for cand in data.get("candidates", []):
        for part in cand.get("content", {}).get("parts", []):
            inline = part.get("inlineData") or part.get("inline_data")
            if inline and inline.get("data"):
                image_bytes = base64.b64decode(inline["data"])
                break
        if image_bytes:
            break

    if not image_bytes:
        raise RuntimeError(f"Gemini API response did not contain image data: {data}")

    RAW_LOGO_PATH.parent.mkdir(parents=True, exist_ok=True)
    RAW_LOGO_PATH.write_bytes(image_bytes)
    print(f"Regenerated raw logo via Gemini ({model}) -> {RAW_LOGO_PATH}")
    return RAW_LOGO_PATH


def build_all_assets(raw_path: Path = RAW_LOGO_PATH) -> dict[str, dict[str, Any]]:
    if not raw_path.exists():
        raise FileNotFoundError(f"Missing raw logo source: {raw_path}")

    with Image.open(raw_path) as raw_img:
        mark = clean_and_crop_mark(raw_img)

    LOGO_256_PATH.parent.mkdir(parents=True, exist_ok=True)
    FAVICON_32_PATH.parent.mkdir(parents=True, exist_ok=True)

    logo_256 = fit_centered_square(mark, 256, padding_ratio=0.07)
    logo_256.save(LOGO_256_PATH, format="PNG", optimize=True)

    logo_64 = fit_centered_square(mark, 64, padding_ratio=0.07)
    logo_64.save(LOGO_64_PATH, format="PNG", optimize=True)

    favicon_32 = fit_centered_square(mark, 32, padding_ratio=0.06)
    favicon_32.save(FAVICON_32_PATH, format="PNG", optimize=True)

    # Apple touch icons render best on opaque white canvas (iOS fills alpha with black).
    apple_180 = fit_centered_square(
        mark,
        180,
        padding_ratio=0.12,
        background=(255, 255, 255, 255),
    ).convert("RGB")
    apple_180.save(APPLE_TOUCH_PATH, format="PNG", optimize=True)

    # Multi-size ICO (16, 32, 48)
    ico_base = fit_centered_square(mark, 256, padding_ratio=0.06)
    ico_base.save(
        FAVICON_ICO_PATH,
        format="ICO",
        sizes=[(16, 16), (32, 32), (48, 48)],
    )

    outputs: dict[str, dict[str, Any]] = {}
    for key, path in [
        ("raw", RAW_LOGO_PATH),
        ("logo_256", LOGO_256_PATH),
        ("logo_64", LOGO_64_PATH),
        ("favicon_32", FAVICON_32_PATH),
        ("apple_touch_icon", APPLE_TOUCH_PATH),
        ("favicon_ico", FAVICON_ICO_PATH),
    ]:
        rel = path.relative_to(ROOT_DIR).as_posix()
        with Image.open(path) as img:
            entry: dict[str, Any] = {
                "path": rel,
                "format": img.format,
                "size": [img.width, img.height],
                "mode": img.mode,
                "bytes": path.stat().st_size,
                "sha256": sha256_file(path),
            }
            if key == "favicon_ico" and "sizes" in img.info:
                entry["ico_sizes"] = sorted(
                    [list(s) for s in img.info["sizes"]], key=lambda item: item[0]
                )
        outputs[key] = entry
    return outputs


def update_provenance_outputs(outputs: dict[str, dict[str, Any]]) -> None:
    if not PROVENANCE_JSON_PATH.exists():
        return
    data = json.loads(PROVENANCE_JSON_PATH.read_text(encoding="utf-8"))
    data["outputs"] = outputs
    PROVENANCE_JSON_PATH.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Build Decision web & favicon logo assets.")
    parser.add_argument(
        "--regenerate-gemini",
        action="store_true",
        help="Regenerate static/assets/decision-logo-raw.png using GEMINI_API_KEY before building derivatives.",
    )
    parser.add_argument(
        "--update-provenance",
        action="store_true",
        help="Update output sizes/hashes in static/assets/logo-provenance.json.",
    )
    args = parser.parse_args()

    if args.regenerate_gemini:
        regenerate_raw_with_gemini()

    outputs = build_all_assets()
    if args.update_provenance:
        update_provenance_outputs(outputs)

    for key, meta in outputs.items():
        print(
            f"{key:18s} {meta['path']:36s} {meta['size'][0]}x{meta['size'][1]} "
            f"{meta['bytes']:>7d}B sha256={meta['sha256'][:12]}..."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
