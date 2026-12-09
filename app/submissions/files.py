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
        # JPEG: decode at reduced scale straight away, so a 50 MP phone photo
        # never sits in memory at full size.
        im.draft("RGB", (MAX_SIDE, MAX_SIDE))
        im = ImageOps.exif_transpose(im)
        im.thumbnail((MAX_SIDE, MAX_SIDE))
        if im.mode in ("RGBA", "LA", "P"):
            out = dest_dir / f"{name}.png"
            im.save(out, "PNG", optimize=True)
        else:
            out = dest_dir / f"{name}.jpg"
            if out.exists() and out.stat().st_mtime >= src.stat().st_mtime:
                return out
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
            except (OSError, Image.DecompressionBombError):
                skipped.append(f.name)
        elif k == "pdf" and f.stat().st_size <= MAX_PDF_BYTES:
            ready.append(str(f))
        else:
            skipped.append(f.name)
    return ready, skipped


def read_file(key: str) -> tuple[bytes, str]:
    """(bytes, media type) of a prepared file from storage, with a clear error if it's gone."""
    from app.storage import FileMissing, store

    try:
        data = store().get(key)
    except FileMissing:
        raise FileNotFoundError(
            f"{Path(key).name} is missing from storage. "
            "Fetch the submissions again (or re-upload the answer key) and retry."
        )
    media = PDF_TYPE if kind(key) == "pdf" else (mimetypes.guess_type(key)[0] or "image/png")
    return data, media


def content_block(path: str) -> dict:
    """A Claude message content block for one prepared file."""
    data, media = read_file(path)
    b64 = base64.standard_b64encode(data).decode()
    block_type = "document" if media == PDF_TYPE else "image"
    return {"type": block_type, "source": {"type": "base64", "media_type": media, "data": b64}}


def bytes_block(data: bytes, media: str = "image/jpeg") -> dict:
    """A Claude image block from bytes already in memory (e.g. one rendered PDF page)."""
    return {"type": "image", "source": {"type": "base64", "media_type": media,
                                         "data": base64.standard_b64encode(data).decode()}}


def submission_pages(file_paths: list[str], max_side: int = MAX_SIDE, max_pages: int = 15) -> list[tuple[int, int, bytes, int, int]]:
    """Every page of a submission's files, numbered 1.. across all files in order (the
    numbering embeddings and splitting by question share): [(page, file_index, jpeg, w, h)]."""
    out, n = [], 0
    for fi, key in enumerate(file_paths, 1):
        pages, _ = page_images(key, max_side=max_side, max_pages=max_pages)
        for data, w, h in pages:
            n += 1
            if n > max_pages:
                return out
            out.append((n, fi, data, w, h))
    return out


def page_images(key: str, max_side: int = MAX_SIDE, max_pages: int = 15) -> tuple[list[tuple[bytes, int, int]], int]:
    """A stored file as JPEG page images: ([(jpeg bytes, width, height)], total pages).
    Images are one page; PDFs are rendered page by page (at most max_pages)."""
    data, media = read_file(key)
    if media != PDF_TYPE:
        with Image.open(io.BytesIO(data)) as im:
            im = ImageOps.exif_transpose(im)
            if max(im.size) <= max_side and media in ("image/jpeg", "image/png"):
                return [(data, im.width, im.height)], 1
            im.thumbnail((max_side, max_side))
            return [_jpeg(im)], 1
    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument(data)
    try:
        total, out = len(pdf), []
        for i in range(min(total, max_pages)):
            page = pdf[i]
            w, h = page.get_size()
            out.append(_jpeg(page.render(scale=min(2.0, max_side / max(w, h))).to_pil()))
        return out, total
    finally:
        pdf.close()


def _jpeg(im) -> tuple[bytes, int, int]:
    buf = io.BytesIO()
    im = im.convert("RGB")
    im.save(buf, "JPEG", quality=85)
    return buf.getvalue(), im.width, im.height


def is_blank(jpeg: bytes, ink_fraction: float = 0.002) -> bool:
    """A page with (almost) no ink: fewer than ink_fraction of its pixels are dark.
    Conservative on purpose: faint writing must not count as blank."""
    with Image.open(io.BytesIO(jpeg)) as im:
        g = im.convert("L")
        g.thumbnail((400, 400))
        hist = g.histogram()
    dark = sum(hist[:170])
    return dark / max(1, sum(hist)) < ink_fraction
