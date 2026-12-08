from __future__ import annotations

import re
import shutil
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from pypdf import PdfReader

from lsi import config
from lsi.io.pdf_reader import build_doc_id, pdf_to_document
from web.engine import LSIEngineService
from web.pdf_assets import extract_pdf_images, get_cached_image_path

STATIC_DIR = Path(__file__).resolve().parent / "static"
SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
YEAR_RE = re.compile(r"^\d{4}$")


class SearchRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=500)
    k: int = Field(default=config.DEFAULT_K, ge=1)
    top_n: int = Field(default=10, ge=1, le=50)
    mode: str = Field(default="both")
    category: str = Field(default="")
    year: str = Field(default="")


class UpdatePdfRequest(BaseModel):
    category: str = Field(..., min_length=1, max_length=64)


class EvalRunRequest(BaseModel):
    ks: list[int] | None = None
    top_n: int = Field(default=config.DEFAULT_TOP_N, ge=1, le=50)
    category: str = Field(default="")
    limit: int | None = Field(default=None, ge=1, le=500)
    custom_queries: list[dict[str, str]] | None = None


class EvalExportRequest(BaseModel):
    rows: list[dict[str, Any]]
    table_name: str = Field(default="metrik_ringkasan")
    caption: str = Field(default="Ringkasan metrik evaluasi SVD-LSI")
    fmt: str = Field(default="tex")


def _sanitize_filename(name: str) -> str:
    base = Path(name or "document.pdf").name
    cleaned = SAFE_FILENAME_RE.sub("_", base).strip("._")
    if not cleaned:
        cleaned = "document"
    if not cleaned.lower().endswith(".pdf"):
        cleaned += ".pdf"
    return cleaned


def _unique_target_path(directory: Path, filename: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    candidate = directory / filename
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    counter = 1
    while True:
        alt = directory / f"{stem}_{counter}{suffix}"
        if not alt.exists():
            return alt
        counter += 1


def create_app(
    engine: LSIEngineService | None = None,
    *,
    auto_load: bool = True,
) -> FastAPI:
    service = engine or LSIEngineService()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if auto_load:
            service.start_background_load()
        yield

    app = FastAPI(
        title="Aviation Accident SVD-LSI Research Portal",
        description="Interactive Information Retrieval, Raw PDF Database, and SVD Diagnostics for Aviation Safety Reports.",
        version="1.0.0",
        lifespan=lifespan,
    )
    app.state.engine = service

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    def root() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/status")
    def api_status() -> dict[str, Any]:
        return service.get_status()

    # ------------------------------------------------------------------
    # Search & Paper-Ready Exports
    # ------------------------------------------------------------------
    @app.post("/api/search")
    def api_search(payload: SearchRequest) -> dict[str, Any]:
        try:
            return service.search(
                payload.query,
                k=payload.k,
                top_n=payload.top_n,
                mode=payload.mode,
                category=payload.category,
                year=payload.year,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.get("/api/search/export")
    def api_export_search(
        query: str = Query(..., min_length=1),
        k: int = Query(default=config.DEFAULT_K, ge=1),
        top_n: int = Query(default=10, ge=1, le=50),
        mode: str = Query(default="both"),
        fmt: str = Query(default="tex"),
    ) -> Response:
        try:
            content, media_type, filename = service.export_search_table(
                query, k=k, top_n=top_n, mode=mode, fmt=fmt
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

        return Response(
            content=content,
            media_type=media_type,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/api/charts/{chart_type}.png")
    def api_chart_png(
        chart_type: str,
        k: int = Query(default=config.DEFAULT_K, ge=1),
        query: str = Query(default=""),
        top_n: int = Query(default=5, ge=1, le=20),
    ) -> Response:
        try:
            png_bytes = service.render_chart_png(chart_type, k=k, query=query, top_n=top_n)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return Response(
            content=png_bytes,
            media_type="image/png",
            headers={"Content-Disposition": f'inline; filename="{chart_type}_k{k}.png"'},
        )

    @app.get("/api/documents/{doc_id}")
    def api_document_detail(doc_id: str) -> dict[str, Any]:
        detail = service.get_document_detail(doc_id)
        if detail is None:
            raise HTTPException(status_code=404, detail=f"Document not found: {doc_id}")
        return detail

    # ------------------------------------------------------------------
    # Raw PDF Database & Upload Manager
    # ------------------------------------------------------------------
    @app.get("/api/pdfs")
    def api_list_pdfs(
        q: str = Query(default=""),
        year: str = Query(default="ALL"),
        category: str = Query(default="ALL"),
        status: str = Query(default="ALL"),
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=25, ge=1, le=100),
    ) -> dict[str, Any]:
        listing = service.db.list_pdfs(
            q=q, year=year, category=category, status=status, page=page, page_size=page_size
        )
        listing["stats"] = service.db.get_stats()
        return listing

    @app.post("/api/pdfs/upload")
    async def api_upload_pdfs(
        files: list[UploadFile] = File(...),
        year: str = Form(default=""),
        category: str = Form(default="AUTO"),
    ) -> dict[str, Any]:
        if not files:
            raise HTTPException(status_code=400, detail="No PDF files provided.")

        target_year = year.strip()
        if not YEAR_RE.match(target_year):
            target_year = str(datetime.now().year)

        cat_input = category.strip().upper()
        use_override = bool(cat_input and cat_input != "AUTO")

        uploaded_reports: list[dict[str, Any]] = []
        any_saved = False

        for upload in files:
            raw_bytes = await upload.read()
            orig_name = upload.filename or "upload.pdf"
            if not orig_name.lower().endswith(".pdf") and not raw_bytes.startswith(b"%PDF"):
                uploaded_reports.append(
                    {
                        "filename": orig_name,
                        "ok": False,
                        "status": "rejected",
                        "message": "Only valid PDF files (.pdf) are accepted.",
                    }
                )
                continue
            if not raw_bytes.startswith(b"%PDF"):
                uploaded_reports.append(
                    {
                        "filename": orig_name,
                        "ok": False,
                        "status": "rejected",
                        "message": "File does not appear to be a valid PDF (missing %PDF header).",
                    }
                )
                continue

            safe_name = _sanitize_filename(orig_name)
            dest_path = _unique_target_path(service.raw_dir / target_year, safe_name)
            dest_path.write_bytes(raw_bytes)
            rel_path = dest_path.relative_to(service.raw_dir).as_posix()
            doc_id = build_doc_id(dest_path)

            page_count = 0
            warnings: list[str] = []
            try:
                reader = PdfReader(str(dest_path))
                page_count = len(reader.pages)
            except Exception as exc:
                warnings.append(f"Could not read PDF page structure: {exc}")

            doc = None
            try:
                doc = pdf_to_document(dest_path, min_words=config.MIN_NARRATIVE_WORDS)
            except Exception as exc:
                warnings.append(f"Text extraction failed: {exc}")

            if doc is not None:
                word_count = len(doc.narrative.split())
                final_category = cat_input if use_override else (doc.category or "UNLABELED")
                status = "pending_index"
                record = service.db.upsert_uploaded_pdf(
                    doc_id=doc.doc_id,
                    filename=dest_path.name,
                    rel_path=rel_path,
                    year=target_year,
                    file_size=len(raw_bytes),
                    page_count=page_count,
                    word_count=word_count,
                    date=doc.date,
                    aircraft_type=doc.aircraft_type,
                    phase=doc.phase,
                    category=final_category,
                    source_url=doc.source_url,
                    narrative_preview=doc.narrative[:360],
                    status=status,
                    category_override=use_override,
                )
                any_saved = True
            else:
                warnings.append(
                    f"Extracted narrative has fewer than {config.MIN_NARRATIVE_WORDS} words "
                    "(scanned PDF without text layer or empty report). Stored in PDF DB, skipped by SVD."
                )
                status = "too_short"
                final_category = cat_input if use_override else "UNLABELED"
                record = service.db.upsert_uploaded_pdf(
                    doc_id=doc_id,
                    filename=dest_path.name,
                    rel_path=rel_path,
                    year=target_year,
                    file_size=len(raw_bytes),
                    page_count=page_count,
                    word_count=0,
                    date="",
                    aircraft_type="",
                    phase="",
                    category=final_category,
                    source_url="",
                    narrative_preview="",
                    status=status,
                    category_override=use_override,
                )

            uploaded_reports.append(
                {
                    "ok": True,
                    "doc_id": record["doc_id"],
                    "filename": record["filename"],
                    "year": record["year"],
                    "category": record["category"],
                    "page_count": record["page_count"],
                    "word_count": record["word_count"],
                    "status": record["status"],
                    "warnings": warnings,
                    "pdf_url": f"/api/pdfs/{record['doc_id']}/file",
                }
            )

        if any_saved:
            service.mark_stale()

        return {
            "uploaded": len([r for r in uploaded_reports if r["ok"]]),
            "rejected": len([r for r in uploaded_reports if not r["ok"]]),
            "needs_rebuild": any_saved,
            "items": uploaded_reports,
        }

    @app.get("/api/pdfs/{doc_id}/file")
    def api_serve_pdf(doc_id: str, download: bool = Query(default=False)) -> FileResponse:
        path = service.db.resolve_pdf_path(doc_id)
        if path is None:
            raise HTTPException(status_code=404, detail=f"Raw PDF not found for {doc_id}")
        disposition = "attachment" if download else "inline"
        return FileResponse(
            path=path,
            media_type="application/pdf",
            headers={"Content-Disposition": f'{disposition}; filename="{path.name}"'},
        )

    @app.get("/api/pdfs/{doc_id}/images")
    def api_pdf_images(doc_id: str) -> dict[str, Any]:
        path = service.db.resolve_pdf_path(doc_id)
        if path is None:
            raise HTTPException(status_code=404, detail=f"Raw PDF not found for {doc_id}")
        manifest = extract_pdf_images(doc_id, path, service.assets_cache_dir)
        if manifest.get("page_count"):
            service.db.update_metadata(doc_id, page_count=manifest["page_count"])
        return manifest

    @app.get("/api/pdfs/{doc_id}/images/{index}")
    def api_serve_pdf_image(doc_id: str, index: int) -> FileResponse:
        img_path = get_cached_image_path(doc_id, index, service.assets_cache_dir)
        if img_path is None:
            pdf_path = service.db.resolve_pdf_path(doc_id)
            if pdf_path is not None:
                extract_pdf_images(doc_id, pdf_path, service.assets_cache_dir)
                img_path = get_cached_image_path(doc_id, index, service.assets_cache_dir)
        if img_path is None:
            raise HTTPException(status_code=404, detail="Image not found")
        return FileResponse(path=img_path, media_type="image/png")

    @app.patch("/api/pdfs/{doc_id}")
    def api_update_pdf(doc_id: str, payload: UpdatePdfRequest) -> dict[str, Any]:
        updated = service.db.update_metadata(doc_id, category=payload.category)
        if updated is None:
            raise HTTPException(status_code=404, detail=f"PDF not found: {doc_id}")
        service.update_document_category_in_memory(doc_id, payload.category)
        return updated

    @app.delete("/api/pdfs/{doc_id}")
    def api_delete_pdf(doc_id: str) -> dict[str, Any]:
        deleted = service.db.delete_pdf(doc_id)
        if not deleted:
            raise HTTPException(status_code=404, detail=f"PDF not found: {doc_id}")
        cache_subdir = service.assets_cache_dir / doc_id
        if cache_subdir.exists():
            shutil.rmtree(cache_subdir, ignore_errors=True)
        service.mark_stale()
        return {"deleted": True, "doc_id": doc_id, "needs_rebuild": True}

    @app.post("/api/index/rebuild")
    def api_rebuild_index() -> dict[str, Any]:
        return service.start_rebuild()

    # ------------------------------------------------------------------
    # SVD Diagnostics & Academic Evaluation Lab
    # ------------------------------------------------------------------
    @app.get("/api/diagnostics/svd")
    def api_svd_diagnostics(k: int = Query(default=config.DEFAULT_K, ge=1)) -> dict[str, Any]:
        try:
            return service.get_svd_diagnostics(k)
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.get("/api/eval/queries")
    def api_eval_queries() -> dict[str, Any]:
        queries = service.list_benchmark_queries()
        categories = sorted({q["target_category"] for q in queries})
        return {"total": len(queries), "categories": categories, "queries": queries}

    @app.post("/api/eval/run")
    def api_eval_run(payload: EvalRunRequest) -> dict[str, Any]:
        try:
            return service.run_evaluation(
                ks=payload.ks,
                top_n=payload.top_n,
                category=payload.category,
                limit=payload.limit,
                custom_queries=payload.custom_queries,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.post("/api/eval/export")
    def api_eval_export(payload: EvalExportRequest) -> Response:
        if not payload.rows:
            raise HTTPException(status_code=400, detail="No rows to export.")
        try:
            content, media_type, filename = service.export_eval_table(
                payload.rows,
                table_name=payload.table_name,
                caption=payload.caption,
                fmt=payload.fmt,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return Response(
            content=content,
            media_type=media_type,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    return app


app = create_app()
