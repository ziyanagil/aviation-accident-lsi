from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from lsi.io.pdf_reader import build_doc_id
from lsi.schemas import Document

YEAR_RE = re.compile(r"^\d{4}$")


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _extract_year(rel_path: Path, doc_date: str = "") -> str:
    if doc_date and len(doc_date) >= 4 and YEAR_RE.match(doc_date[:4]):
        return doc_date[:4]
    if len(rel_path.parts) > 1 and YEAR_RE.match(rel_path.parts[0]):
        return rel_path.parts[0]
    match = re.search(r"(19|20)\d{2}", rel_path.name)
    return match.group(0) if match else "Unknown"


class PdfDatabase:
    """SQLite metadata store synchronized with raw PDF files on disk."""

    def __init__(self, db_path: Path, raw_dir: Path):
        self.db_path = Path(db_path)
        self.raw_dir = Path(raw_dir)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pdfs (
                    doc_id TEXT PRIMARY KEY,
                    filename TEXT NOT NULL,
                    rel_path TEXT NOT NULL UNIQUE,
                    year TEXT NOT NULL DEFAULT 'Unknown',
                    file_size INTEGER NOT NULL DEFAULT 0,
                    page_count INTEGER NOT NULL DEFAULT 0,
                    word_count INTEGER NOT NULL DEFAULT 0,
                    date TEXT NOT NULL DEFAULT '',
                    aircraft_type TEXT NOT NULL DEFAULT '',
                    phase TEXT NOT NULL DEFAULT '',
                    category TEXT NOT NULL DEFAULT 'UNLABELED',
                    source_url TEXT NOT NULL DEFAULT '',
                    narrative_preview TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'not_indexed',
                    is_user_upload INTEGER NOT NULL DEFAULT 0,
                    category_override INTEGER NOT NULL DEFAULT 0,
                    uploaded_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_pdfs_year ON pdfs(year)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_pdfs_category ON pdfs(category)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_pdfs_status ON pdfs(status)")

    def sync_with_filesystem_and_dataset(self, documents: list[Document]) -> dict[str, int]:
        """Fast synchronization of raw PDFs on disk against the indexed dataset."""
        doc_map = {d.doc_id: d for d in documents}
        now = _utc_now()
        pdf_files = sorted(self.raw_dir.rglob("*.pdf"))

        seen_doc_ids: set[str] = set()
        inserted = 0
        updated = 0

        with self._connect() as conn:
            existing_rows = {
                row["doc_id"]: dict(row)
                for row in conn.execute("SELECT * FROM pdfs").fetchall()
            }

            for pdf_path in pdf_files:
                try:
                    rel = pdf_path.relative_to(self.raw_dir)
                    stat = pdf_path.stat()
                except OSError:
                    continue

                doc_id = build_doc_id(pdf_path)
                if doc_id in seen_doc_ids:
                    continue
                seen_doc_ids.add(doc_id)

                doc = doc_map.get(doc_id)
                existing = existing_rows.get(doc_id)
                year = _extract_year(rel, doc.date if doc else "")
                rel_str = rel.as_posix()

                if doc is not None:
                    word_count = len(doc.narrative.split())
                    preview = doc.narrative[:360]
                    status = "indexed"
                    date = doc.date
                    aircraft_type = doc.aircraft_type
                    phase = doc.phase
                    source_url = doc.source_url
                    category = (
                        existing["category"]
                        if existing and existing["category_override"]
                        else (doc.category or "UNLABELED")
                    )
                else:
                    word_count = existing["word_count"] if existing else 0
                    preview = existing["narrative_preview"] if existing else ""
                    if existing and existing["status"] in ("pending_index", "too_short", "error"):
                        status = existing["status"]
                    else:
                        status = "not_indexed"
                    date = existing["date"] if existing else ""
                    aircraft_type = existing["aircraft_type"] if existing else ""
                    phase = existing["phase"] if existing else ""
                    source_url = existing["source_url"] if existing else ""
                    category = existing["category"] if existing else "UNLABELED"

                if existing is None:
                    mtime_iso = datetime.fromtimestamp(
                        stat.st_mtime, tz=timezone.utc
                    ).strftime("%Y-%m-%dT%H:%M:%SZ")
                    conn.execute(
                        """
                        INSERT INTO pdfs (
                            doc_id, filename, rel_path, year, file_size, page_count,
                            word_count, date, aircraft_type, phase, category, source_url,
                            narrative_preview, status, is_user_upload, category_override,
                            uploaded_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?)
                        """,
                        (
                            doc_id,
                            pdf_path.name,
                            rel_str,
                            year,
                            stat.st_size,
                            word_count,
                            date,
                            aircraft_type,
                            phase,
                            category,
                            source_url,
                            preview,
                            status,
                            mtime_iso,
                            now,
                        ),
                    )
                    inserted += 1
                else:
                    conn.execute(
                        """
                        UPDATE pdfs
                        SET filename = ?, rel_path = ?, year = ?, file_size = ?,
                            word_count = ?, date = ?, aircraft_type = ?, phase = ?,
                            category = ?, source_url = ?, narrative_preview = ?,
                            status = ?, updated_at = ?
                        WHERE doc_id = ?
                        """,
                        (
                            pdf_path.name,
                            rel_str,
                            year,
                            stat.st_size,
                            word_count,
                            date,
                            aircraft_type,
                            phase,
                            category,
                            source_url,
                            preview,
                            status,
                            now,
                            doc_id,
                        ),
                    )
                    updated += 1

            stale_ids = [did for did in existing_rows if did not in seen_doc_ids]
            for did in stale_ids:
                conn.execute("DELETE FROM pdfs WHERE doc_id = ?", (did,))

        return {"inserted": inserted, "updated": updated, "removed": len(stale_ids), "total": len(seen_doc_ids)}

    def upsert_uploaded_pdf(
        self,
        *,
        doc_id: str,
        filename: str,
        rel_path: str,
        year: str,
        file_size: int,
        page_count: int,
        word_count: int,
        date: str,
        aircraft_type: str,
        phase: str,
        category: str,
        source_url: str,
        narrative_preview: str,
        status: str,
        category_override: bool = False,
    ) -> dict[str, Any]:
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO pdfs (
                    doc_id, filename, rel_path, year, file_size, page_count,
                    word_count, date, aircraft_type, phase, category, source_url,
                    narrative_preview, status, is_user_upload, category_override,
                    uploaded_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                ON CONFLICT(doc_id) DO UPDATE SET
                    filename = excluded.filename,
                    rel_path = excluded.rel_path,
                    year = excluded.year,
                    file_size = excluded.file_size,
                    page_count = excluded.page_count,
                    word_count = excluded.word_count,
                    date = excluded.date,
                    aircraft_type = excluded.aircraft_type,
                    phase = excluded.phase,
                    category = excluded.category,
                    source_url = excluded.source_url,
                    narrative_preview = excluded.narrative_preview,
                    status = excluded.status,
                    is_user_upload = 1,
                    category_override = excluded.category_override,
                    updated_at = excluded.updated_at
                """,
                (
                    doc_id,
                    filename,
                    rel_path,
                    year,
                    file_size,
                    page_count,
                    word_count,
                    date,
                    aircraft_type,
                    phase,
                    category,
                    source_url,
                    narrative_preview,
                    status,
                    1 if category_override else 0,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM pdfs WHERE doc_id = ?", (doc_id,)).fetchone()
        return dict(row) if row else {}

    def get_pdf(self, doc_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM pdfs WHERE doc_id = ?", (doc_id,)).fetchone()
        return dict(row) if row else None

    def resolve_pdf_path(self, doc_id: str) -> Path | None:
        record = self.get_pdf(doc_id)
        if not record:
            return None
        path = (self.raw_dir / record["rel_path"]).resolve()
        try:
            path.relative_to(self.raw_dir.resolve())
        except ValueError:
            return None
        return path if path.exists() else None

    def get_doc_pdf_map(self) -> dict[str, dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT doc_id, filename, rel_path, year, file_size, page_count, status FROM pdfs"
            ).fetchall()
        return {row["doc_id"]: dict(row) for row in rows}

    def list_pdfs(
        self,
        *,
        q: str = "",
        year: str = "",
        category: str = "",
        status: str = "",
        page: int = 1,
        page_size: int = 25,
    ) -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []
        if q.strip():
            like = f"%{q.strip()}%"
            clauses.append(
                "(doc_id LIKE ? OR filename LIKE ? OR aircraft_type LIKE ? OR narrative_preview LIKE ?)"
            )
            params.extend([like, like, like, like])
        if year and year != "ALL":
            clauses.append("year = ?")
            params.append(year)
        if category and category != "ALL":
            clauses.append("category = ?")
            params.append(category)
        if status and status != "ALL":
            clauses.append("status = ?")
            params.append(status)

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        offset = max(0, (page - 1) * page_size)

        with self._connect() as conn:
            total = conn.execute(f"SELECT COUNT(*) FROM pdfs {where}", params).fetchone()[0]
            rows = conn.execute(
                f"""
                SELECT * FROM pdfs {where}
                ORDER BY is_user_upload DESC, updated_at DESC, year DESC, filename ASC
                LIMIT ? OFFSET ?
                """,
                [*params, page_size, offset],
            ).fetchall()

        return {
            "total": int(total),
            "page": page,
            "page_size": page_size,
            "pages": max(1, (int(total) + page_size - 1) // page_size),
            "items": [dict(r) for r in rows],
        }

    def update_metadata(self, doc_id: str, category: str | None = None, page_count: int | None = None) -> dict[str, Any] | None:
        now = _utc_now()
        with self._connect() as conn:
            existing = conn.execute("SELECT * FROM pdfs WHERE doc_id = ?", (doc_id,)).fetchone()
            if existing is None:
                return None
            if category is not None:
                conn.execute(
                    "UPDATE pdfs SET category = ?, category_override = 1, updated_at = ? WHERE doc_id = ?",
                    (category.strip().upper() or "UNLABELED", now, doc_id),
                )
            if page_count is not None:
                conn.execute(
                    "UPDATE pdfs SET page_count = ?, updated_at = ? WHERE doc_id = ?",
                    (int(page_count), now, doc_id),
                )
            row = conn.execute("SELECT * FROM pdfs WHERE doc_id = ?", (doc_id,)).fetchone()
        return dict(row) if row else None

    def delete_pdf(self, doc_id: str) -> bool:
        path = self.resolve_pdf_path(doc_id)
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM pdfs WHERE doc_id = ?", (doc_id,))
            deleted = cur.rowcount > 0
        if path and path.exists():
            try:
                path.unlink()
            except OSError:
                pass
        return deleted

    def get_category_overrides(self) -> dict[str, str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT doc_id, category FROM pdfs WHERE category_override = 1"
            ).fetchall()
        return {row["doc_id"]: row["category"] for row in rows}

    def get_stats(self) -> dict[str, Any]:
        with self._connect() as conn:
            total = conn.execute("SELECT COUNT(*) FROM pdfs").fetchone()[0]
            total_bytes = conn.execute("SELECT COALESCE(SUM(file_size), 0) FROM pdfs").fetchone()[0]
            by_status = {
                row["status"]: row["cnt"]
                for row in conn.execute("SELECT status, COUNT(*) AS cnt FROM pdfs GROUP BY status").fetchall()
            }
            by_category = {
                row["category"]: row["cnt"]
                for row in conn.execute("SELECT category, COUNT(*) AS cnt FROM pdfs GROUP BY category ORDER BY cnt DESC").fetchall()
            }
            years = [
                row["year"]
                for row in conn.execute("SELECT DISTINCT year FROM pdfs ORDER BY year DESC").fetchall()
            ]
            user_uploads = conn.execute("SELECT COUNT(*) FROM pdfs WHERE is_user_upload = 1").fetchone()[0]
        return {
            "total_pdfs": int(total),
            "total_bytes": int(total_bytes),
            "by_status": by_status,
            "by_category": by_category,
            "years": years,
            "user_uploads": int(user_uploads),
            "pending_index": int(by_status.get("pending_index", 0)),
        }
