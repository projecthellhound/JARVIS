"""
Generic image upload and preparation helpers for JARVIS.

These are the provider-agnostic pieces that used to live in the image
geolocation engine: path safety, upload validation, and downscaling for
vision models. Image *geolocation* (EXIF GPS extraction, place-name
resolution, reverse visual search) moved to Roxz.
"""

import io
import base64
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Optional, Tuple

from PIL import Image


PROJECT_ROOT = Path(__file__).resolve().parent.parent
UPLOADS_DIR = PROJECT_ROOT / "data" / "uploads"
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)

MAX_IMAGE_SIZE_BYTES = 10 * 1024 * 1024  # 10 MB limit
ALLOWED_IMAGE_FORMATS = ("JPEG", "PNG", "WEBP")


def validate_safe_image_path(image_path: str) -> Optional[Path]:
    """
    Validates that image_path:
    1. Is a non-empty string.
    2. Does not contain null bytes.
    3. Resolves strictly inside UPLOADS_DIR.
    4. Is not a symlink (neither the target nor within its resolved path).
    5. Exists and is a regular file.
    Returns resolved Path if safe and valid, else None.
    """
    if not image_path or not isinstance(image_path, str):
        return None
    if "\0" in image_path:
        return None
    try:
        p = Path(image_path)
        if p.is_symlink():
            return None
        uploads_resolved = UPLOADS_DIR.resolve()
        if not p.is_absolute():
            resolved = (UPLOADS_DIR / p).resolve()
        else:
            resolved = p.resolve()
        if not resolved.is_relative_to(uploads_resolved):
            return None
        if resolved.is_symlink():
            return None
        if not resolved.exists() or not resolved.is_file():
            return None
        return resolved
    except Exception:
        return None


def save_uploaded_image(raw_bytes: bytes, orig_filename: str = "") -> Tuple[Optional[Path], Optional[str]]:
    """
    Validates and securely saves an uploaded image:
    - Enforces <= 10MB limit.
    - Uses Pillow to verify format in ("JPEG", "PNG", "WEBP").
    - Generates a random UUID filename.
    Returns (saved_path, error_message).
    """
    if len(raw_bytes) > MAX_IMAGE_SIZE_BYTES:
        return None, f"Image exceeds 10MB limit ({len(raw_bytes)} bytes)"
    if len(raw_bytes) == 0:
        return None, "Empty image data"

    try:
        stream = io.BytesIO(raw_bytes)
        with Image.open(stream) as img:
            fmt = (img.format or "").upper()
            if fmt not in ALLOWED_IMAGE_FORMATS:
                return None, f"Unsupported image format: {fmt or 'unknown'}. Only JPEG, PNG, and WEBP supported."
            img.verify()
    except Exception as e:
        return None, f"Corrupted or invalid image: {e}"

    ext_map = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp"}
    ext = ext_map.get(fmt, "jpg")
    safe_name = f"{uuid.uuid4().hex}.{ext}"
    dest_path = UPLOADS_DIR / safe_name
    try:
        dest_path.write_bytes(raw_bytes)
        return dest_path, None
    except Exception as e:
        return None, f"Failed to save image: {e}"


def copy_image_to_clipboard(image_path: str) -> bool:
    """Copy an uploaded image to the system clipboard via wl-copy or xclip."""
    safe_p = validate_safe_image_path(image_path)
    if not safe_p:
        return False
    if shutil.which("wl-copy"):
        try:
            subprocess.run(["wl-copy", "-t", "image/png"], input=safe_p.read_bytes(), check=True, timeout=2)
            return True
        except Exception:
            pass
    if shutil.which("xclip"):
        try:
            subprocess.run(["xclip", "-selection", "clipboard", "-target", "image/png", "-i", str(safe_p)], check=True, timeout=2)
            return True
        except Exception:
            pass
    return False


def open_image_folder(image_path: str) -> bool:
    """Open the uploads folder containing an image in the system file manager."""
    safe_p = validate_safe_image_path(image_path)
    if not safe_p:
        return False
    folder = safe_p.parent
    if folder != UPLOADS_DIR.resolve():
        return False
    if shutil.which("xdg-open"):
        try:
            subprocess.Popen(["xdg-open", str(folder)])
            return True
        except Exception:
            pass
    return False


def downscale_image_for_model(image_path: str, max_dimension: int = 1024) -> Tuple[bytes, str]:
    """Downscale image to <= max_dimension JPEG preserving aspect ratio."""
    with Image.open(image_path) as img:
        img = img.convert("RGB")
        w, h = img.size
        if max(w, h) > max_dimension:
            scale = max_dimension / max(w, h)
            new_w = max(1, int(w * scale))
            new_h = max(1, int(h * scale))
            img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85)
        raw_bytes = buf.getvalue()
        b64 = base64.b64encode(raw_bytes).decode("utf-8")
        return raw_bytes, b64
