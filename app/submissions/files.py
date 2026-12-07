"""Service I (part 2): prepare submission files for Claude.

No OCR step: Claude reads the student's pages directly (typed text, handwriting
and diagrams). Images are shrunk to fit the API's limits; PDFs are sent as-is.
"""

import base64
import io
import mimetypes
from pathlib import Path

from PIL import Image, ImageOps

IMAGE_TYPES = {"image/png", "image/jpeg", "image/webp", "image/gif"}
PDF_TYPE = "application/pdf"
MAX_SIDE = 1568           # longest image side Claude uses without downscaling
MAX_PDF_BYTES = 30 * 1024 * 1024


class UnsupportedFile(Exception):
    pass


def kind(path: str | Path) -> str:
    media = mimetypes.guess_type(str(path))[0] or ""
    if media in IMAGE_TYPES or media.startswith("image/"):
        return "image"
    if media == PDF_TYPE:
        return "pdf"
    return "other"


def prepare_image(src: Path, dest_dir: Path, name: str | None = None) -> Path:
    """Fix phone-photo rotation, shrink to MAX_SIDE, save as JPEG/PNG."""
    name = name or src.stem
    dest_dir.mkdir(parents=True, exist_ok=True)
    with Image.open(src) as im:
        im = ImageOps.exif_transpose(im)
        im.thumbnail((MAX_SIDE, MAX_SIDE))
        if im.mode in ("RGBA", "LA", "P"):
            out = dest_dir / f"{name}.png"
            im.save(out, "PNG", optimize=True)
        else:
            out = dest_dir / f"{name}.jpg"
            im.convert("RGB").save(out, "JPEG", quality=85)
    return out


def prepare(files: list[Path], dest_dir: Path) -> tuple[list[str], list[str]]:
    """Returns (ready file paths, names of files that can't be graded)."""
    ready, skipped = [], []
    for i, f in enumerate(files, 1):
        k = kind(f)
        if k == "image":
            try:
                ready.append(str(prepare_image(f, dest_dir, f"{i:02d}_{f.stem}")))
            except OSError:
                skipped.append(f.name)
        elif k == "pdf" and f.stat().st_size <= MAX_PDF_BYTES:
            ready.append(str(f))
        else:
            skipped.append(f.name)
    return ready, skipped


def content_block(path: str) -> dict:
    """A Claude message content block for one prepared file."""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(
            f"{p.name} is missing: files are temporary on free hosting. "
            "Sync the submissions again (or re-upload the answer key) and retry."
        )
    data = base64.standard_b64encode(p.read_bytes()).decode()
    if kind(p) == "pdf":
        return {"type": "document", "source": {"type": "base64", "media_type": PDF_TYPE, "data": data}}
    media = mimetypes.guess_type(str(p))[0] or "image/png"
    return {"type": "image", "source": {"type": "base64", "media_type": media, "data": data}}
