"""Service I (part 2): OCR + layout analysis.

PDF/JPEG/PNG → page images → PP-Structure layout regions:
  text regions   → PaddleOCR text
  figure regions → cropped PNGs (sent to Claude as images later)

PaddleOCR is heavy, so it is imported lazily and installed with:
    pip install -e ".[ocr]"
"""

from dataclasses import dataclass, field
from pathlib import Path

IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp"}


@dataclass
class OcrResult:
    text: str = ""
    diagram_paths: list[str] = field(default_factory=list)
    confidence: float = 1.0


_engine = None


def _get_engine():
    global _engine
    if _engine is None:
        try:
            from paddleocr import PPStructure
        except ImportError as e:
            raise RuntimeError('OCR not installed: pip install -e ".[ocr]"') from e
        _engine = PPStructure(show_log=False, lang="en")
    return _engine


def _page_images(path: Path) -> list:
    import cv2
    import numpy as np

    if path.suffix.lower() == ".pdf":
        from pdf2image import convert_from_path

        return [cv2.cvtColor(np.array(p), cv2.COLOR_RGB2BGR) for p in convert_from_path(path, dpi=200)]
    if path.suffix.lower() in IMAGE_EXT:
        return [cv2.imread(str(path))]
    return []


def extract(files: list[Path], out_dir: Path) -> OcrResult:
    import cv2

    engine = _get_engine()
    out_dir.mkdir(parents=True, exist_ok=True)
    texts, diagrams, confs = [], [], []

    for f in files:
        for page_no, img in enumerate(_page_images(f)):
            regions = sorted(engine(img), key=lambda r: (r["bbox"][1], r["bbox"][0]))
            for i, region in enumerate(regions):
                if region["type"] in ("figure", "equation") and "img" in region:
                    p = out_dir / f"{f.stem}_p{page_no}_fig{i}.png"
                    cv2.imwrite(str(p), region["img"])
                    diagrams.append(str(p))
                elif isinstance(region.get("res"), list):
                    for line in region["res"]:
                        texts.append(line["text"])
                        confs.append(float(line["confidence"]))

    return OcrResult(
        text="\n".join(texts),
        diagram_paths=diagrams,
        confidence=min(confs) if confs else (1.0 if diagrams else 0.0),
    )
