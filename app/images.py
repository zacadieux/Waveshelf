"""Cover thumbnails: right-sized, square, letterbox-free JPEGs cached on disk.

A 3000px embedded cover is several MB; the library grid only needs ~320px and track rows ~128px.
"""
import logging
import os
import threading

from PIL import Image, ImageOps

from . import config

log = logging.getLogger("waveshelf.images")
SIZES = (128, 320, 640)
THUMB_DIR = os.path.join(config.COVER_DIR, "thumbs")
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def pick_size(requested: int | None) -> int:
    if not requested:
        return 640
    return next((s for s in SIZES if s >= requested), SIZES[-1])


def _trim_bars(img: Image.Image) -> Image.Image:
    """Remove black (or near-black) bars around the picture, e.g. YouTube thumbnails of 16:9 videos."""
    gray = img.convert("L")
    bbox = gray.point(lambda p: 255 if p > 22 else 0).getbbox()
    if not bbox:
        return img
    left, top, right, bottom = bbox
    w, h = img.size
    trimmed_area = (right - left) * (bottom - top)
    # Only trim real bars: a noticeable band, and the remaining picture still substantial.
    if trimmed_area < 0.92 * w * h and (right - left) > w * 0.4 and (bottom - top) > h * 0.3:
        return img.crop(bbox)
    return img


def thumbnail(source: str, size: int) -> str | None:
    """Path to a cached square JPEG of `source` at `size` px (created on first use)."""
    try:
        st = os.stat(source)
    except OSError:
        return None
    name = f"{os.path.splitext(os.path.basename(source))[0]}_{size}_{int(st.st_mtime)}.jpg"
    out = os.path.join(THUMB_DIR, name)
    if os.path.exists(out):
        return out
    with _locks_guard:
        lock = _locks.setdefault(out, threading.Lock())
    with lock:
        if os.path.exists(out):
            return out
        try:
            os.makedirs(THUMB_DIR, exist_ok=True)
            with Image.open(source) as im:
                im.draft("RGB", (size * 2, size * 2))  # fast JPEG downscale on load
                img = ImageOps.exif_transpose(im).convert("RGB")
            img = _trim_bars(img)
            img = ImageOps.fit(img, (size, size), Image.Resampling.LANCZOS, centering=(0.5, 0.5))
            tmp = out + ".part"
            img.save(tmp, "JPEG", quality=84, optimize=False, progressive=True)
            os.replace(tmp, out)
            # Old thumbnails of this cover (previous versions) are no longer needed.
            stem = os.path.splitext(os.path.basename(source))[0] + f"_{size}_"
            for f in os.listdir(THUMB_DIR):
                if f.startswith(stem) and f != name:
                    try:
                        os.remove(os.path.join(THUMB_DIR, f))
                    except OSError:
                        pass
            return out
        except Exception as exc:
            log.info("Couldn't make a thumbnail of %s: %s", source, exc)
            return None
        finally:
            with _locks_guard:
                _locks.pop(out, None)


def mosaic(sources: list[str], size: int) -> str | None:
    """A 2x2 grid of four covers (like a mixtape sleeve), cached on disk. Needs four different covers."""
    import hashlib
    if len(sources) < 4:
        return None
    try:
        key = "|".join(f"{s}:{int(os.stat(s).st_mtime)}" for s in sources[:4])
    except OSError:
        return None
    out = os.path.join(THUMB_DIR, f"mosaic_{hashlib.sha1(key.encode()).hexdigest()[:16]}_{size}.jpg")
    if os.path.exists(out):
        return out
    half = size // 2
    tiles = [thumbnail(s, pick_size(half)) for s in sources[:4]]
    if not all(tiles):
        return None
    try:
        sheet = Image.new("RGB", (half * 2, half * 2))
        for i, tile in enumerate(tiles):
            with Image.open(tile) as im:
                sheet.paste(im.convert("RGB").resize((half, half), Image.Resampling.LANCZOS), ((i % 2) * half, (i // 2) * half))
        os.makedirs(THUMB_DIR, exist_ok=True)
        tmp = out + ".part"
        sheet.save(tmp, "JPEG", quality=84, progressive=True)
        os.replace(tmp, out)
        _prune_mosaics()
        return out
    except Exception as exc:
        log.info("Couldn't make a playlist cover: %s", exc)
        return None


def _prune_mosaics(keep: int = 300) -> None:
    """Playlist covers change whenever a playlist does; keep only the most recent few hundred."""
    try:
        files = [os.path.join(THUMB_DIR, f) for f in os.listdir(THUMB_DIR) if f.startswith("mosaic_")]
        if len(files) > keep:
            files.sort(key=lambda f: os.stat(f).st_mtime)
            for f in files[:-keep]:
                os.remove(f)
    except OSError:
        pass
