#!/usr/bin/env python3
"""
E-Ink Frame Service
- Picks a random unused Spanish refrán every 24 hours
- Generates art representing it via Poe API
- Uploads to Immich with the refrán embedded in metadata
- Serves latest image from Immich album to the ESP32 via HTTP
"""

import asyncio
import json
import logging
import os
import random
import threading
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Optional, Tuple

import fastapi_poe as fp
import numpy as np
import requests
from apscheduler.schedulers.background import BackgroundScheduler
from flask import Flask, jsonify, send_file
from numba import jit
from PIL import Image, ImageEnhance, PngImagePlugin

# ─── Configuration ────────────────────────────────────────────────────────────
IMMICH_URL         = "http://192.168.1.142:2283"
IMMICH_API_KEY     = "HFojVUz054LKtY6YHZv7OGhdOzJz85gP1HqHXlQYwE"
IMMICH_ALBUM_ID    = "63a49d0a-63ab-49bc-a464-cc3a53b5c430"
POE_API_KEY        = os.environ.get("POE_API_KEY", "")
POE_BOT            = "nano-banana-2"
DISPLAY_WIDTH      = 960
DISPLAY_HEIGHT     = 680
SERVICE_PORT       = 8080
DATA_DIR           = Path("/opt/eink-service/data")
BMP_PATH           = DATA_DIR / "current.bmp"
PNG_PATH           = DATA_DIR / "current.png"
RAW_PATH           = DATA_DIR / "current.raw"
USED_REFRANES_PATH = DATA_DIR / "used_refranes.json"
REFRANES_FILE      = Path("/opt/eink-service/refranes.txt")
BRIGHTNESS = 1.2  # Pull back slightly to avoid washing out
CONTRAST   = 1.8  # Boost contrast so blacks are deeper and whites are purer

PROMPT_STYLES = [
    "ink wash painting, painterly brushwork, tonal depth, realistic",
    "Gustave Doré engraving style, dense cross-hatching, dramatic chiaroscuro, black and white",
    "German Expressionist woodcut print, bold black lines, stark contrast, no midtones",
    "steel engraving, fine cross-hatching, detailed line work, 19th century illustration style",
    "scratchboard illustration, white lines on black ground, fine detail, high contrast",
    "pen and ink illustration, stippling and cross-hatching, fine line work, high contrast",
    "Caravaggio-style chiaroscuro painting, extreme light and shadow, deep blacks, monochromatic",
    "Japanese woodblock print, bold outlines, flat black and white areas, strong composition",
    "Honoré Daumier-style lithograph, bold tonal contrast, expressive line work, 19th century",
    "sumi-e ink wash, bold brushwork, deep blacks, high contrast, minimal composition",
    "mezzotint print, deep velvety blacks, bright highlights, dramatic tonal contrast",
    "Victorian silhouette illustration, pure black on white, fine detail, no midtones",
]

# Fallback if refranes.txt is missing
REFRANES_BUILTIN = [
    "A caballo regalado no le mires el diente",
    "Más vale tarde que nunca",
    "No hay mal que por bien no venga",
    "En casa del herrero, cuchillo de palo",
    "A quien madruga, Dios le ayuda",
]

# ─── Logging ──────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("/opt/eink-service/service.log"),
    ]
)
log = logging.getLogger(__name__)

# ─── Refranes management ──────────────────────────────────────────────────────
def load_refranes() -> list:
    if REFRANES_FILE.exists():
        lines = REFRANES_FILE.read_text(encoding="utf-8").splitlines()
        refranes = [l.strip() for l in lines if l.strip() and not l.startswith("#")]
        log.info(f"Loaded {len(refranes)} refranes from {REFRANES_FILE}")
        return refranes
    log.warning(f"{REFRANES_FILE} not found — using built-in fallback list")
    return REFRANES_BUILTIN

def load_used_refranes() -> set:
    if USED_REFRANES_PATH.exists():
        try:
            return set(json.loads(USED_REFRANES_PATH.read_text(encoding="utf-8")))
        except Exception as e:
            log.error(f"Failed to load used_refranes.json: {e}")
    return set()

def save_used_refranes(used: set):
    try:
        USED_REFRANES_PATH.write_text(
            json.dumps(sorted(used), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception as e:
        log.error(f"Failed to save used_refranes.json: {e}")

def pick_refran() -> str:
    """Pick a random unused refrán. Does NOT mark it as used yet."""
    all_refranes = load_refranes()
    used = load_used_refranes()
    remaining = [r for r in all_refranes if r not in used]

    if not remaining:
        log.info(f"All {len(all_refranes)} refranes used — resetting and starting over")
        save_used_refranes(set())
        remaining = all_refranes

    chosen = random.choice(remaining)
    used_count = len(all_refranes) - len(remaining)
    log.info(f"Picked refrán [{used_count + 1}/{len(all_refranes)}]: {chosen!r}")
    return chosen

def mark_refran_used(refran: str):
    """Mark a refrán as used. Called only after the image is successfully saved."""
    used = load_used_refranes()
    used.add(refran)
    save_used_refranes(used)
    log.info(f"Marked as used: {refran!r}")

# ─── Prompt builder ───────────────────────────────────────────────────────────
def build_prompt(refran: str) -> str:
    style = random.choice(PROMPT_STYLES)
    log.info(f"Selected style: {style!r}")
    return (
        f"{style}. "
        f"A scene depicting the Spanish proverb: \"{refran}\". "
        f"The composition should metaphorically or literally represent the proverb's meaning "
        f"through figures, landscape, or objects. "
        f"At the very bottom of the image, a small decorative ribbon or banner contains "
        f"the text \"{refran}\" in bold, thick lettering, clearly legible. "
        "No color. Black and white only. Extreme tonal contrast."
    )

# ─── Immich integration ───────────────────────────────────────────────────────
def fetch_latest_from_immich() -> Optional[bytes]:
    """Fetch the most recently uploaded image from the Immich album."""
    headers = {"x-api-key": IMMICH_API_KEY}

    try:
        resp = requests.get(
            f"{IMMICH_URL}/api/albums/{IMMICH_ALBUM_ID}",
            headers=headers,
            timeout=10,
        )
        resp.raise_for_status()
    except requests.RequestException as e:
        log.error(f"Immich album fetch error: {e}")
        return None

    assets = resp.json().get("assets", [])
    if not assets:
        log.warning("Immich album is empty")
        return None

    # Sort by fileCreatedAt descending so the newest is always first
    try:
        assets.sort(key=lambda a: a.get("fileCreatedAt", ""), reverse=True)
    except Exception:
        pass  # fall back to last element in list

    asset_id = assets[0]["id"]
    log.info(f"Fetching latest Immich asset: {asset_id}")

    try:
        dl = requests.get(
            f"{IMMICH_URL}/api/assets/{asset_id}/original",
            headers=headers,
            timeout=30,
        )
        dl.raise_for_status()
        log.info(f"Downloaded {len(dl.content)} bytes from Immich")
        return dl.content
    except requests.RequestException as e:
        log.error(f"Immich download error for {asset_id}: {e}")
        return None

def upload_to_immich(
    img: Image.Image, filename: str, prompt: str, refran: str
) -> Optional[str]:
    headers = {"x-api-key": IMMICH_API_KEY}
    now = datetime.now(timezone.utc).isoformat()

    # Embed both the refrán and the full prompt as PNG tEXt chunks
    pnginfo = PngImagePlugin.PngInfo()
    pnginfo.add_text("Description", f"{refran}\n\nPrompt:\n{prompt}")

    buf = BytesIO()
    img.save(buf, format="PNG", pnginfo=pnginfo)
    buf.seek(0)

    try:
        resp = requests.post(
            f"{IMMICH_URL}/api/assets",
            headers=headers,
            files={"assetData": (filename, buf, "image/png")},
            data={
                "deviceAssetId": filename,
                "deviceId": "eink-service",
                "fileCreatedAt": now,
                "fileModifiedAt": now,
            },
            timeout=30,
        )
    except requests.RequestException as e:
        log.error(f"Immich upload error: {e}")
        return None

    if resp.status_code not in (200, 201):
        log.error(f"Immich upload failed: {resp.status_code} — {resp.text}")
        return None

    asset_id = resp.json().get("id")
    log.info(f"Uploaded to Immich — asset ID: {asset_id}")

    # Add to album
    try:
        resp2 = requests.put(
            f"{IMMICH_URL}/api/albums/{IMMICH_ALBUM_ID}/assets",
            headers={**headers, "Content-Type": "application/json"},
            json={"ids": [asset_id]},
            timeout=10,
        )
        if resp2.status_code not in (200, 201):
            log.error(f"Add to album failed: {resp2.status_code} — {resp2.text}")
        else:
            log.info(f"Added asset {asset_id} to album")
    except requests.RequestException as e:
        log.error(f"Add to album error: {e}")

    return asset_id

# ─── Flask app ────────────────────────────────────────────────────────────────
app = Flask(__name__)

@app.route("/displays/queue.png")
def serve_png():
    """Serve the latest image from Immich, with local cache as fallback."""
    image_bytes = fetch_latest_from_immich()
    if image_bytes:
        return send_file(BytesIO(image_bytes), mimetype="image/png")
    # Fall back to local cache if Immich is unreachable
    if PNG_PATH.exists():
        log.warning("Immich unavailable — serving local cached PNG")
        return send_file(PNG_PATH, mimetype="image/png")
    return jsonify({"error": "No image available"}), 404

@app.route("/image.bmp")
def serve_bmp():
    if not BMP_PATH.exists():
        return jsonify({"error": "No image available yet"}), 404
    return send_file(BMP_PATH, mimetype="image/bmp")

@app.route("/image.raw")
def serve_raw():
    if not RAW_PATH.exists():
        return jsonify({"error": "No image available yet"}), 404
    return send_file(RAW_PATH, mimetype="application/octet-stream")

@app.route("/health")
def health():
    last_updated = None
    if PNG_PATH.exists():
        last_updated = datetime.fromtimestamp(
            PNG_PATH.stat().st_mtime, tz=timezone.utc
        ).isoformat()
    immich_reachable = False
    try:
        r = requests.get(
            f"{IMMICH_URL}/api/server/ping",
            headers={"x-api-key": IMMICH_API_KEY},
            timeout=3,
        )
        immich_reachable = r.ok
    except Exception:
        pass
    return jsonify({
        "status": "ok",
        "immich_reachable": immich_reachable,
        "local_cache_available": PNG_PATH.exists(),
        "last_updated": last_updated,
    })

@app.route("/refranes")
def refranes_status():
    """Shows progress through the refranes list."""
    all_refranes = load_refranes()
    used = load_used_refranes()
    remaining = [r for r in all_refranes if r not in used]
    return jsonify({
        "total": len(all_refranes),
        "used": len(used),
        "remaining": len(remaining),
        "used_list": sorted(used),
        "remaining_list": sorted(remaining),
    })

# ─── Atkinson dithering ───────────────────────────────────────────────────────
@jit(nopython=True)
def _atkinson_dither_array(img: np.ndarray):
    """In-place Atkinson dithering to 2 levels (0, 255) for binary e-ink display."""
    frac = 8
    neighbours = np.array([[1, 0], [2, 0], [-1, 1], [0, 1], [1, 1], [0, 2]])

    height, width = img.shape
    for y in range(height):
        for x in range(width):
            old = min(img[y, x], 255)
            new = 255 if old >= 128 else 0
            err = (old - new) // frac
            img[y, x] = new
            for i in range(len(neighbours)):
                nx = x + neighbours[i, 0]
                ny = y + neighbours[i, 1]
                if 0 <= nx < width and 0 <= ny < height:
                    val = img[ny, nx] + err
                    img[ny, nx] = min(255, max(0, val))


def atkinson_dither(image: Image.Image) -> Image.Image:
    img = np.array(image.convert("L"), dtype=np.int32)
    _atkinson_dither_array(img)
    return Image.fromarray(np.uint8(img))

# ─── Image processing ─────────────────────────────────────────────────────────
def process_for_eink(img: Image.Image, brightness: float = BRIGHTNESS, contrast: float = CONTRAST) -> Image.Image:
    img = img.convert("RGB")
    img_ratio     = img.width / img.height
    display_ratio = DISPLAY_WIDTH / DISPLAY_HEIGHT

    if img_ratio > display_ratio:
        new_h = DISPLAY_HEIGHT
        new_w = int(new_h * img_ratio)
    else:
        new_w = DISPLAY_WIDTH
        new_h = int(new_w / img_ratio)

    img = img.resize((new_w, new_h), Image.LANCZOS)

    left = (new_w - DISPLAY_WIDTH)  // 2
    top  = (new_h - DISPLAY_HEIGHT) // 2
    img  = img.crop((left, top, left + DISPLAY_WIDTH, top + DISPLAY_HEIGHT))

    # Apply brightness then contrast before dithering
    # log.info(f"Applying brightness: {brightness}, contrast: {contrast}")
    # img = ImageEnhance.Brightness(img).enhance(brightness)
    # img = ImageEnhance.Contrast(img).enhance(contrast)

    return atkinson_dither(img)

# ─── Poe API ──────────────────────────────────────────────────────────────────
async def _call_poe(refran: str) -> Optional[Tuple[Image.Image, str]]:
    prompt = build_prompt(refran)
    log.info(f"Full prompt: {prompt}")
    message = fp.ProtocolMessage(role="user", content=prompt, parameters={"aspect_ratio": "4:3"})
    full_text = ""
    image_url = None

    try:
        async for partial in fp.get_bot_response(
            messages=[message],
            bot_name=POE_BOT,
            api_key=POE_API_KEY,
        ):
            if partial.attachment:
                log.info(f"Attachment received: url={partial.attachment.url!r}")
                image_url = partial.attachment.url
            if partial.text:
                full_text += partial.text

    except Exception as e:
        log.error(f"Poe API error: {e}")
        return None

    log.info(f"Response text: {len(full_text)} chars | image_url={image_url!r}")

    if not image_url:
        log.error(f"No attachment received.\nFull text:\n{full_text}")
        return None

    log.info(f"Downloading image: {image_url}")
    try:
        r = requests.get(image_url, timeout=60)
        r.raise_for_status()
        return Image.open(BytesIO(r.content)), prompt
    except Exception as e:
        log.error(f"Download failed: {e}")
        return None

def generate_image(refran: str) -> Optional[Tuple[Image.Image, str]]:
    return asyncio.run(_call_poe(refran))

# ─── Main refresh cycle ───────────────────────────────────────────────────────
def refresh_image():
    log.info("══ Starting image refresh ══")

    refran = pick_refran()
    result = generate_image(refran)

    if result is None:
        log.error("Image generation failed — refrán NOT marked as used, will retry next cycle")
        return

    raw_img, prompt = result
    processed = process_for_eink(raw_img)
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    processed.save(BMP_PATH, format="BMP")
    log.info(f"Saved BMP → {BMP_PATH}")

    processed.save(PNG_PATH, format="PNG")
    log.info(f"Saved PNG → {PNG_PATH}")

    RAW_PATH.write_bytes(processed.tobytes())
    log.info(f"Saved RAW → {RAW_PATH} ({RAW_PATH.stat().st_size} bytes)")

    # Mark as used only after the image is safely on disk
    mark_refran_used(refran)

    filename = f"eink-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}.png"
    upload_to_immich(processed, filename, prompt, refran)

    log.info("══ Refresh complete ══")

# ─── Entry point ──────────────────────────────────────────────────────────────
if __name__ == "__main__":
    if not POE_API_KEY:
        log.warning("POE_API_KEY is not set — image generation will fail!")

    DATA_DIR.mkdir(parents=True, exist_ok=True)

    threading.Thread(target=refresh_image, daemon=True).start()

    scheduler = BackgroundScheduler()
    scheduler.add_job(refresh_image, "interval", hours=24)
    scheduler.start()
    log.info("Scheduler started — refresh interval: 24 hours")

    log.info(f"HTTP server starting on 0.0.0.0:{SERVICE_PORT}")
    app.run(host="0.0.0.0", port=SERVICE_PORT, threaded=True)