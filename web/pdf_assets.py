from __future__ import annotations

import io
import json
import logging
from pathlib import Path
from typing import Any

from PIL import Image
from pypdf import PdfReader

logger = logging.getLogger(__name__)

MIN_IMAGE_DIM = 48
MAX_OUTPUT_WIDTH = 1400


def extract_pdf_images(
    doc_id: str,
    pdf_path: Path,
    cache_dir: Path,
    *,
    max_pages: int = 12,
    max_images: int = 6,
) -> dict[str, Any]:
    """Lazily extract and cache meaningful embedded images from a raw PDF."""
    doc_cache = Path(cache_dir) / doc_id
    manifest_path = doc_cache / "manifest.json"
    pdf_mtime = pdf_path.stat().st_mtime if pdf_path.exists() else 0.0

    if manifest_path.exists():
        try:
            cached = json.loads(manifest_path.read_text(encoding="utf-8"))
            if cached.get("pdf_mtime") == pdf_mtime:
                return cached
        except Exception:
            pass

    doc_cache.mkdir(parents=True, exist_ok=True)
    for old_file in doc_cache.glob("img_*.png"):
        try:
            old_file.unlink()
        except OSError:
            pass

    images_meta: list[dict[str, Any]] = []
    page_count = 0

    try:
        reader = PdfReader(str(pdf_path))
        page_count = len(reader.pages)
        seen_hashes: set[tuple[int, int, bytes]] = set()

        for page_idx, page in enumerate(reader.pages[:max_pages], start=1):
            if len(images_meta) >= max_images:
                break
            try:
                page_images = list(page.images)
            except Exception as exc:
                logger.debug("Gagal baca gambar halaman %s di %s: %s", page_idx, doc_id, exc)
                continue

            for raw_img in page_images:
                if len(images_meta) >= max_images:
                    break
                try:
                    img_bytes = raw_img.data
                    if not img_bytes:
                        continue
                    with Image.open(io.BytesIO(img_bytes)) as pil_img:
                        width, height = pil_img.size
                        if width < MIN_IMAGE_DIM or height < MIN_IMAGE_DIM:
                            continue
                        # Deduplicate repeated headers/logos inside the same PDF
                        sig = (width, height, img_bytes[:128])
                        if sig in seen_hashes:
                            continue
                        seen_hashes.add(sig)

                        if pil_img.mode not in ("RGB", "RGBA"):
                            pil_img = pil_img.convert("RGB")
                        if pil_img.width > MAX_OUTPUT_WIDTH:
                            ratio = MAX_OUTPUT_WIDTH / pil_img.width
                            pil_img = pil_img.resize(
                                (MAX_OUTPUT_WIDTH, max(1, int(pil_img.height * ratio))),
                                Image.Resampling.LANCZOS,
                            )

                        idx = len(images_meta)
                        out_name = f"img_{idx}.png"
                        out_path = doc_cache / out_name
                        pil_img.save(out_path, format="PNG", optimize=True)
                        images_meta.append(
                            {
                                "index": idx,
                                "page": page_idx,
                                "width": pil_img.width,
                                "height": pil_img.height,
                                "filename": out_name,
                                "url": f"/api/pdfs/{doc_id}/images/{idx}",
                            }
                        )
                except Exception as exc:
                    logger.debug("Lewati gambar tidak terbaca di %s hal %s: %s", doc_id, page_idx, exc)
                    continue
    except Exception as exc:
        logger.warning("Gagal mengekstrak aset PDF %s: %s", pdf_path, exc)

    manifest = {
        "doc_id": doc_id,
        "page_count": page_count,
        "pdf_mtime": pdf_mtime,
        "images": images_meta,
    }
    try:
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    except OSError:
        pass
    return manifest


def get_cached_image_path(doc_id: str, index: int, cache_dir: Path) -> Path | None:
    path = (Path(cache_dir) / doc_id / f"img_{index}.png").resolve()
    try:
        path.relative_to(Path(cache_dir).resolve())
    except ValueError:
        return None
    return path if path.exists() else None
