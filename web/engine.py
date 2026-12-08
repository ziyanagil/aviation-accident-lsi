from __future__ import annotations

import io
import json
import logging
import re
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from lsi import config
from lsi.analysis import evaluation, exporter
from lsi.engine.retriever import Retriever
from lsi.io.loader import load_documents, save_documents
from lsi.io.pdf_reader import ingest_pdfs
from lsi.nlp.tokenizer import preprocess, remove_stopwords, stem_tokens, tokenize
from lsi.schemas import MODE_LSI, MODE_VSM, Document, EvalQuery, IndexParams
from web.db import PdfDatabase

logger = logging.getLogger(__name__)
YEAR_IN_ID_RE = re.compile(r"ASN-((?:19|20)\d{2})-")


def _doc_year(doc: Document, pdf_meta: dict[str, Any] | None = None) -> str:
    if pdf_meta and pdf_meta.get("year") and pdf_meta["year"] != "Unknown":
        return str(pdf_meta["year"])
    if doc.date and len(doc.date) >= 4 and doc.date[:4].isdigit():
        return doc.date[:4]
    match = YEAR_IN_ID_RE.search(doc.doc_id)
    return match.group(1) if match else "Unknown"


def _build_snippet(narrative: str, query_terms: list[str], max_len: int = 340) -> str:
    if len(narrative) <= max_len:
        return narrative
    lowered = narrative.lower()
    first_pos = -1
    for term in query_terms:
        if len(term) < 3:
            continue
        idx = lowered.find(term.lower())
        if idx != -1 and (first_pos == -1 or idx < first_pos):
            first_pos = idx
    if first_pos == -1:
        return narrative[:max_len].rsplit(" ", 1)[0] + "..."
    start = max(0, first_pos - 90)
    end = min(len(narrative), start + max_len)
    snippet = narrative[start:end]
    if start > 0:
        snippet = "..." + snippet.split(" ", 1)[-1]
    if end < len(narrative):
        snippet = snippet.rsplit(" ", 1)[0] + "..."
    return snippet


def _sample_curve_indices(total: int, k: int, dense_head: int = 120, tail_points: int = 120) -> list[int]:
    """Keep dense 1..dense_head indices plus evenly spaced tail + exact k."""
    if total <= dense_head + tail_points:
        return list(range(1, total + 1))
    head = list(range(1, dense_head + 1))
    tail = np.linspace(dense_head + 1, total, tail_points, dtype=int).tolist()
    merged = set(head) | set(tail) | {1, total}
    if 1 <= k <= total:
        merged.add(k)
    return sorted(merged)


def load_eval_queries_flexible(path: Path) -> list[dict[str, Any]]:
    """Load queries.json cleanly even when entries include extra keys like 'id'."""
    if not path.exists():
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    items: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw, start=1):
        if isinstance(entry, str):
            q = entry.strip()
            if q:
                items.append({"id": idx, "query": q, "target_category": "UNLABELED", "note": ""})
        elif isinstance(entry, dict) and entry.get("query"):
            items.append(
                {
                    "id": entry.get("id", idx),
                    "query": str(entry["query"]).strip(),
                    "target_category": str(entry.get("target_category", "UNLABELED")).strip().upper(),
                    "note": str(entry.get("note", "")),
                }
            )
    return items


class LSIEngineService:
    """Thread-safe coordinator for the in-memory SVD-LSI Retriever, PDF DB, and analytics."""

    def __init__(
        self,
        *,
        raw_dir: Path = config.RAW_DIR,
        dataset_path: Path = config.DATASET_PATH,
        cache_path: Path = config.CACHE_PATH,
        queries_path: Path = config.QUERIES_PATH,
        db_path: Path | None = None,
        assets_cache_dir: Path | None = None,
        params: IndexParams | None = None,
    ):
        self.raw_dir = Path(raw_dir)
        self.dataset_path = Path(dataset_path)
        self.cache_path = Path(cache_path)
        self.queries_path = Path(queries_path)
        self.db_path = Path(db_path) if db_path else (self.dataset_path.parent / "pdf_database.sqlite3")
        self.assets_cache_dir = Path(assets_cache_dir) if assets_cache_dir else (config.OUTPUT_DIR / "web_cache" / "images")
        self.params = params or IndexParams(
            tf_mode=config.DEFAULT_TF_MODE,
            min_df=config.DEFAULT_MIN_DF,
            use_stemming=config.DEFAULT_USE_STEMMING,
        )

        self.db = PdfDatabase(self.db_path, self.raw_dir)
        self._lock = threading.RLock()
        self._retriever: Retriever | None = None
        self._doc_index: dict[str, int] = {}
        self._vsm_doc_norms: np.ndarray | None = None
        self._orthogonality_cache: tuple[float, float] | None = None
        self._top_concepts_cache: list[dict[str, Any]] | None = None

        self._state: str = "initializing"  # initializing | loading | ready | rebuilding | empty | error
        self._error: str | None = None
        self._load_time_sec: float | None = None
        self._cache_hit: bool | None = None
        self._index_stale: bool = False
        self._rebuild_status: dict[str, Any] = {
            "running": False,
            "stage": "idle",
            "message": "",
            "started_at": None,
            "finished_at": None,
            "error": None,
        }

    # ------------------------------------------------------------------
    # Lifecycle & Loading
    # ------------------------------------------------------------------
    def start_background_load(self) -> None:
        thread = threading.Thread(target=self.load_sync, daemon=True, name="lsi-loader")
        thread.start()

    def load_sync(self) -> None:
        with self._lock:
            self._state = "loading"
            self._error = None

        t0 = time.perf_counter()
        try:
            documents: list[Document] = []
            if self.dataset_path.exists():
                documents = load_documents(self.dataset_path)

            self.db.sync_with_filesystem_and_dataset(documents)

            # Apply any persisted user category overrides from SQLite
            overrides = self.db.get_category_overrides()
            if overrides and documents:
                documents = [
                    replace(d, category=overrides[d.doc_id]) if d.doc_id in overrides else d
                    for d in documents
                ]

            if not documents:
                with self._lock:
                    self._retriever = None
                    self._doc_index = {}
                    self._state = "empty"
                    self._load_time_sec = round(time.perf_counter() - t0, 2)
                return

            retriever, cache_hit = Retriever.load_or_build(
                documents, self.params, self.cache_path, force=False
            )
            vsm_norms = np.linalg.norm(retriever.matrix, axis=0)
            elapsed = round(time.perf_counter() - t0, 2)

            with self._lock:
                self._retriever = retriever
                self._doc_index = {d.doc_id: i for i, d in enumerate(retriever.documents)}
                self._vsm_doc_norms = vsm_norms
                self._orthogonality_cache = None
                self._top_concepts_cache = None
                self._state = "ready"
                self._load_time_sec = elapsed
                self._cache_hit = cache_hit
                self._index_stale = self.db.get_stats()["pending_index"] > 0

            logger.info(
                "LSI engine ready in %.2fs (docs=%d, vocab=%d, rank=%d, cache_hit=%s)",
                elapsed,
                len(retriever.documents),
                len(retriever.vectorizer.vocab),
                retriever.lsi.rank,
                cache_hit,
            )
        except Exception as exc:
            logger.exception("Failed to initialize LSI engine")
            with self._lock:
                self._state = "error"
                self._error = str(exc)

    def _require_retriever(self) -> Retriever:
        with self._lock:
            if self._retriever is None:
                if self._state in ("initializing", "loading"):
                    raise RuntimeError("Index is still loading into memory. Please retry in a few seconds.")
                if self._state == "empty":
                    raise RuntimeError("Corpus is empty. Upload PDF files and rebuild the index first.")
                raise RuntimeError(self._error or "Index is not available.")
            return self._retriever

    def mark_stale(self) -> None:
        with self._lock:
            self._index_stale = True

    def update_document_category_in_memory(self, doc_id: str, category: str) -> None:
        """Immediately update ground-truth category in memory and CSV without full SVD rebuild."""
        clean_cat = category.strip().upper() or "UNLABELED"
        with self._lock:
            if self._retriever is not None and doc_id in self._doc_index:
                idx = self._doc_index[doc_id]
                self._retriever.documents[idx] = replace(self._retriever.documents[idx], category=clean_cat)
                self._retriever.categories[idx] = clean_cat
                try:
                    save_documents(self._retriever.documents, self.dataset_path)
                except Exception as exc:
                    logger.warning("Failed to persist category update to CSV: %s", exc)

    def get_status(self) -> dict[str, Any]:
        pdf_stats = self.db.get_stats()
        with self._lock:
            retriever = self._retriever
            base: dict[str, Any] = {
                "state": self._state,
                "error": self._error,
                "load_time_sec": self._load_time_sec,
                "cache_hit": self._cache_hit,
                "index_stale": self._index_stale or pdf_stats["pending_index"] > 0,
                "params": {
                    "tf_mode": self.params.tf_mode,
                    "min_df": self.params.min_df,
                    "use_stemming": self.params.use_stemming,
                },
                "rebuild": dict(self._rebuild_status),
                "pdf_db": pdf_stats,
            }
            if retriever is not None:
                m, n = retriever.lsi.shape
                rank = retriever.lsi.rank
                default_k = min(config.DEFAULT_K, rank)
                cat_counts = pd.Series([d.category or "UNLABELED" for d in retriever.documents]).value_counts().to_dict()
                years = sorted({_doc_year(d) for d in retriever.documents}, reverse=True)
                base["corpus"] = {
                    "n_docs": n,
                    "vocab_size": m,
                    "rank": rank,
                    "default_k": default_k,
                    "energy_at_default_k": round(retriever.lsi.energy(default_k), 2),
                    "categories": {str(k): int(v) for k, v in cat_counts.items()},
                    "years": years,
                }
            else:
                base["corpus"] = None
            return base

    # ------------------------------------------------------------------
    # Query Inspection & Search
    # ------------------------------------------------------------------
    def inspect_query(self, query: str) -> dict[str, Any]:
        retriever = self._require_retriever()
        raw_tokens = tokenize(query)
        filtered = remove_stopwords(raw_tokens)
        stemmed = stem_tokens(filtered) if retriever.params.use_stemming else list(filtered)
        q_vec = retriever.vectorizer.transform_query(stemmed)

        matched: list[dict[str, Any]] = []
        oov: list[str] = []
        seen_matched: set[str] = set()
        seen_oov: set[str] = set()

        for orig, stem in zip(filtered, stemmed):
            idx = retriever.vectorizer.term_index.get(stem)
            if idx is not None:
                if stem not in seen_matched:
                    seen_matched.add(stem)
                    matched.append(
                        {
                            "term": stem,
                            "source_token": orig,
                            "idf": round(float(retriever.vectorizer.idf[idx]), 4),
                            "tfidf_weight": round(float(q_vec[idx]), 4),
                        }
                    )
            else:
                if stem not in seen_oov:
                    seen_oov.add(stem)
                    oov.append(orig)

        matched.sort(key=lambda item: item["tfidf_weight"], reverse=True)
        return {
            "raw_query": query,
            "raw_tokens": raw_tokens,
            "filtered_tokens": filtered,
            "stemmed_tokens": stemmed,
            "use_stemming": retriever.params.use_stemming,
            "matched_terms": matched,
            "oov_terms": oov,
            "q_norm": round(float(np.linalg.norm(q_vec)), 4),
        }

    def search(
        self,
        query: str,
        *,
        k: int = config.DEFAULT_K,
        top_n: int = 10,
        mode: str = "both",
        category: str = "",
        year: str = "",
    ) -> dict[str, Any]:
        retriever = self._require_retriever()
        t0 = time.perf_counter()

        clean_query = query.strip()
        if not clean_query:
            raise ValueError("Query cannot be empty.")

        k = max(1, min(int(k), retriever.lsi.rank))
        top_n = max(1, min(int(top_n), len(retriever.documents), 50))
        mode = mode.lower() if mode else "both"
        if mode not in ("both", MODE_LSI, MODE_VSM):
            raise ValueError(f"Unsupported mode: {mode}")

        inspection = self.inspect_query(clean_query)
        q_vec = retriever.query_vector(clean_query)
        vsm_scores = self._fast_vsm_scores(retriever, q_vec)
        lsi_scores, q_hat_k = self._fast_lsi_scores(retriever, q_vec, k)

        # Global ranks across full corpus
        vsm_order_all = np.argsort(-vsm_scores, kind="stable")
        lsi_order_all = np.argsort(-lsi_scores, kind="stable")
        vsm_rank_of = np.empty(len(vsm_scores), dtype=int)
        lsi_rank_of = np.empty(len(lsi_scores), dtype=int)
        vsm_rank_of[vsm_order_all] = np.arange(1, len(vsm_scores) + 1)
        lsi_rank_of[lsi_order_all] = np.arange(1, len(lsi_scores) + 1)

        pdf_map = self.db.get_doc_pdf_map()

        # Optional category/year filtering
        cat_filter = category.strip().upper() if category and category != "ALL" else ""
        year_filter = year.strip() if year and year != "ALL" else ""

        def matches_filter(doc_idx: int) -> bool:
            doc = retriever.documents[doc_idx]
            if cat_filter and (doc.category or "UNLABELED").upper() != cat_filter:
                return False
            if year_filter:
                doc_yr = _doc_year(doc, pdf_map.get(doc.doc_id))
                if doc_yr != year_filter:
                    return False
            return True

        primary_order = vsm_order_all if mode == MODE_VSM else lsi_order_all
        filtered_indices = [int(i) for i in primary_order if matches_filter(int(i))]
        chosen = filtered_indices[:top_n]

        vsm_filtered_top = [int(i) for i in vsm_order_all if matches_filter(int(i))][:top_n]
        lsi_filtered_top = [int(i) for i in lsi_order_all if matches_filter(int(i))][:top_n]

        highlight_terms = list({*inspection["filtered_tokens"], *[m["term"] for m in inspection["matched_terms"]]})

        def serialize_hit(rank_pos: int, doc_idx: int) -> dict[str, Any]:
            doc = retriever.documents[doc_idx]
            pdf_meta = pdf_map.get(doc.doc_id)
            v_rank = int(vsm_rank_of[doc_idx])
            l_rank = int(lsi_rank_of[doc_idx])
            return {
                "rank": rank_pos,
                "doc_id": doc.doc_id,
                "category": doc.category or "UNLABELED",
                "date": doc.date,
                "year": _doc_year(doc, pdf_meta),
                "aircraft_type": doc.aircraft_type,
                "phase": doc.phase,
                "source_url": doc.source_url,
                "lsi_score": round(float(lsi_scores[doc_idx]), 4),
                "vsm_score": round(float(vsm_scores[doc_idx]), 4),
                "score": round(float(vsm_scores[doc_idx] if mode == MODE_VSM else lsi_scores[doc_idx]), 4),
                "lsi_rank": l_rank,
                "vsm_rank": v_rank,
                "rank_shift": v_rank - l_rank,  # positive means LSI promoted this doc higher than VSM
                "word_count": len(doc.narrative.split()),
                "snippet": _build_snippet(doc.narrative, highlight_terms),
                "has_pdf": pdf_meta is not None,
                "pdf_filename": pdf_meta["filename"] if pdf_meta else None,
                "pdf_size": pdf_meta["file_size"] if pdf_meta else 0,
                "pdf_url": f"/api/pdfs/{doc.doc_id}/file" if pdf_meta else None,
                "images_url": f"/api/pdfs/{doc.doc_id}/images" if pdf_meta else None,
            }

        results = [serialize_hit(pos, idx) for pos, idx in enumerate(chosen, start=1)]

        comparison_rows = []
        for pos in range(min(len(vsm_filtered_top), len(lsi_filtered_top))):
            vi = vsm_filtered_top[pos]
            li = lsi_filtered_top[pos]
            comparison_rows.append(
                {
                    "rank": pos + 1,
                    "vsm_doc_id": retriever.doc_ids[vi],
                    "vsm_category": retriever.documents[vi].category or "UNLABELED",
                    "vsm_score": round(float(vsm_scores[vi]), 4),
                    "lsi_doc_id": retriever.doc_ids[li],
                    "lsi_category": retriever.documents[li].category or "UNLABELED",
                    "lsi_score": round(float(lsi_scores[li]), 4),
                }
            )

        # Chart 1: VSM vs LSI score comparison for top chosen docs
        score_comparison = [
            {
                "doc_id": retriever.doc_ids[idx],
                "short_label": retriever.doc_ids[idx][-24:],
                "category": retriever.documents[idx].category or "UNLABELED",
                "vsm_score": round(float(vsm_scores[idx]), 4),
                "lsi_score": round(float(lsi_scores[idx]), 4),
            }
            for idx in chosen[: min(10, len(chosen))]
        ]

        # Chart 2: Similarity score vs k for top 5 docs (single sparse projection at max_k)
        sweep_ks = sorted({kv for kv in config.K_SWEEP if 1 <= kv <= retriever.lsi.rank} | {k})
        top5_for_sweep = chosen[: min(5, len(chosen))]
        score_vs_k_series = []
        if top5_for_sweep:
            max_k = max(sweep_ks)
            nz_terms = np.flatnonzero(q_vec)
            if nz_terms.size > 0:
                q_hat_max = (q_vec[nz_terms] @ retriever.lsi.factors.U[nz_terms, :max_k]) / retriever.lsi.factors.S[:max_k]
            else:
                q_hat_max = np.zeros(max_k, dtype=float)
            top_vt = retriever.lsi.factors.Vt[:max_k, top5_for_sweep]  # shape (max_k, <=5)
            per_k_top: dict[int, np.ndarray] = {}
            for kv in sweep_ks:
                qk = q_hat_max[:kv]
                q_norm = float(np.linalg.norm(qk))
                if q_norm == 0.0:
                    per_k_top[kv] = np.zeros(len(top5_for_sweep))
                else:
                    sub_v = top_vt[:kv, :].T
                    v_norms = np.linalg.norm(sub_v, axis=1)
                    denom = q_norm * v_norms
                    scores_k = np.zeros(len(top5_for_sweep))
                    nz = denom > 0
                    scores_k[nz] = (sub_v[nz] @ qk) / denom[nz]
                    per_k_top[kv] = scores_k
            for pos_i, idx in enumerate(top5_for_sweep):
                score_vs_k_series.append(
                    {
                        "doc_id": retriever.doc_ids[idx],
                        "category": retriever.documents[idx].category or "UNLABELED",
                        "scores": [round(float(per_k_top[kv][pos_i]), 4) for kv in sweep_ks],
                    }
                )

        # Chart 3: 2D/3D Latent Space Projection (normalized V_k coordinates + projected query q_hat)
        latent_projection = self._build_latent_projection(
            retriever, clean_query, q_hat_k, k, chosen[: min(20, len(chosen))], lsi_scores
        )

        # Overlap stats between top-N VSM and top-N LSI
        overlap_count = len(set(vsm_filtered_top) & set(lsi_filtered_top))
        semantic_discoveries = sum(
            1 for idx in lsi_filtered_top if float(vsm_scores[idx]) < 0.05 and float(lsi_scores[idx]) >= 0.15
        )

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return {
            "query": clean_query,
            "k": k,
            "top_n": top_n,
            "mode": mode,
            "elapsed_ms": elapsed_ms,
            "total_candidates": len(filtered_indices),
            "inspection": inspection,
            "summary": {
                "overlap_top_n": overlap_count,
                "semantic_discoveries": semantic_discoveries,
                "top_lsi_score": results[0]["lsi_score"] if results else 0.0,
                "top_vsm_score": round(float(vsm_scores[vsm_filtered_top[0]]), 4) if vsm_filtered_top else 0.0,
                "energy_percent": round(retriever.lsi.energy(k), 2),
                "frobenius_error": round(retriever.lsi.theoretical_error(k), 4),
            },
            "results": results,
            "comparison_table": comparison_rows,
            "charts": {
                "score_comparison": score_comparison,
                "score_vs_k": {"ks": sweep_ks, "series": score_vs_k_series},
                "latent_projection": latent_projection,
            },
        }

    def _fast_vsm_scores(self, retriever: Retriever, q_vec: np.ndarray) -> np.ndarray:
        q_norm = float(np.linalg.norm(q_vec))
        if q_norm == 0.0:
            return np.zeros(len(retriever.documents), dtype=float)
        with self._lock:
            doc_norms = self._vsm_doc_norms
        if doc_norms is None or len(doc_norms) != len(retriever.documents):
            doc_norms = np.linalg.norm(retriever.matrix, axis=0)
            with self._lock:
                self._vsm_doc_norms = doc_norms
        nz_terms = np.flatnonzero(q_vec)
        dots = q_vec[nz_terms] @ retriever.matrix[nz_terms, :]
        denom = q_norm * doc_norms
        scores = np.zeros(len(retriever.documents), dtype=float)
        valid = denom > 0
        scores[valid] = dots[valid] / denom[valid]
        return scores

    @staticmethod
    def _fast_lsi_scores(retriever: Retriever, q_vec: np.ndarray, k: int) -> tuple[np.ndarray, np.ndarray]:
        nz_terms = np.flatnonzero(q_vec)
        if nz_terms.size == 0:
            return np.zeros(len(retriever.documents), dtype=float), np.zeros(k, dtype=float)
        q_hat = (q_vec[nz_terms] @ retriever.lsi.factors.U[nz_terms, :k]) / retriever.lsi.factors.S[:k]
        q_norm = float(np.linalg.norm(q_hat))
        if q_norm == 0.0:
            return np.zeros(len(retriever.documents), dtype=float), q_hat
        doc_vecs = retriever.lsi.factors.Vt[:k, :].T
        doc_norms = np.linalg.norm(doc_vecs, axis=1)
        denom = q_norm * doc_norms
        scores = np.zeros(len(retriever.documents), dtype=float)
        valid = denom > 0
        scores[valid] = (doc_vecs[valid] @ q_hat) / denom[valid]
        return scores, q_hat

    def _build_latent_projection(
        self,
        retriever: Retriever,
        query: str,
        q_hat: np.ndarray,
        k: int,
        top_indices: list[int],
        lsi_scores: np.ndarray,
    ) -> dict[str, Any]:
        doc_vecs = retriever.lsi.factors.Vt[:k, :].T

        q_norm = float(np.linalg.norm(q_hat))
        q_unit = (q_hat / q_norm) if q_norm > 1e-12 else np.zeros_like(q_hat)

        doc_norms = np.linalg.norm(doc_vecs, axis=1, keepdims=True)
        safe_norms = np.where(doc_norms > 1e-12, doc_norms, 1.0)
        doc_unit = doc_vecs / safe_norms

        def coords(vec: np.ndarray) -> tuple[float, float, float]:
            c1 = float(vec[0]) if len(vec) > 0 else 0.0
            c2 = float(vec[1]) if len(vec) > 1 else 0.0
            c3 = float(vec[2]) if len(vec) > 2 else 0.0
            return round(c1, 4), round(c2, 4), round(c3, 4)

        top_set = set(top_indices)
        n_docs = len(retriever.documents)
        bg_limit = min(140, n_docs)
        step = max(1, n_docs // max(1, bg_limit))
        bg_indices = [i for i in range(0, n_docs, step) if i not in top_set][:bg_limit]

        points = []
        for idx in bg_indices:
            c1, c2, c3 = coords(doc_unit[idx])
            points.append(
                {
                    "doc_id": retriever.doc_ids[idx],
                    "category": retriever.documents[idx].category or "UNLABELED",
                    "score": round(float(lsi_scores[idx]), 4),
                    "is_top": False,
                    "c1": c1,
                    "c2": c2,
                    "c3": c3,
                }
            )
        for rank_pos, idx in enumerate(top_indices, start=1):
            c1, c2, c3 = coords(doc_unit[idx])
            points.append(
                {
                    "doc_id": retriever.doc_ids[idx],
                    "category": retriever.documents[idx].category or "UNLABELED",
                    "score": round(float(lsi_scores[idx]), 4),
                    "is_top": True,
                    "rank": rank_pos,
                    "c1": c1,
                    "c2": c2,
                    "c3": c3,
                }
            )

        qc1, qc2, qc3 = coords(q_unit)
        return {
            "query_point": {"label": query, "c1": qc1, "c2": qc2, "c3": qc3, "has_signal": q_norm > 1e-12},
            "points": points,
        }

    def get_document_detail(self, doc_id: str) -> dict[str, Any] | None:
        pdf_meta = self.db.get_pdf(doc_id)
        with self._lock:
            retriever = self._retriever
            idx = self._doc_index.get(doc_id) if retriever is not None else None
            doc = retriever.documents[idx] if (retriever is not None and idx is not None) else None

        if doc is None and pdf_meta is None:
            return None

        if doc is not None:
            return {
                "doc_id": doc.doc_id,
                "date": doc.date,
                "year": _doc_year(doc, pdf_meta),
                "aircraft_type": doc.aircraft_type,
                "phase": doc.phase,
                "category": doc.category or "UNLABELED",
                "source_url": doc.source_url,
                "narrative": doc.narrative,
                "word_count": len(doc.narrative.split()),
                "has_pdf": pdf_meta is not None,
                "pdf_filename": pdf_meta["filename"] if pdf_meta else None,
                "pdf_size": pdf_meta["file_size"] if pdf_meta else 0,
                "pdf_url": f"/api/pdfs/{doc.doc_id}/file" if pdf_meta else None,
                "images_url": f"/api/pdfs/{doc.doc_id}/images" if pdf_meta else None,
                "status": pdf_meta["status"] if pdf_meta else "indexed",
            }

        assert pdf_meta is not None
        return {
            "doc_id": pdf_meta["doc_id"],
            "date": pdf_meta["date"],
            "year": pdf_meta["year"],
            "aircraft_type": pdf_meta["aircraft_type"],
            "phase": pdf_meta["phase"],
            "category": pdf_meta["category"],
            "source_url": pdf_meta["source_url"],
            "narrative": pdf_meta["narrative_preview"],
            "word_count": pdf_meta["word_count"],
            "has_pdf": True,
            "pdf_filename": pdf_meta["filename"],
            "pdf_size": pdf_meta["file_size"],
            "pdf_url": f"/api/pdfs/{pdf_meta['doc_id']}/file",
            "images_url": f"/api/pdfs/{pdf_meta['doc_id']}/images",
            "status": pdf_meta["status"],
        }

    # ------------------------------------------------------------------
    # SVD Diagnostics & Latent Concept Explorer
    # ------------------------------------------------------------------
    def _get_orthogonality(self, retriever: Retriever) -> tuple[float, float]:
        with self._lock:
            if self._orthogonality_cache is not None:
                return self._orthogonality_cache
        left, right = retriever.lsi.orthogonality_error()
        with self._lock:
            self._orthogonality_cache = (left, right)
        return left, right

    def _get_top_concepts(self, retriever: Retriever, n_concepts: int = 10, n_terms: int = 6) -> list[dict[str, Any]]:
        with self._lock:
            if self._top_concepts_cache is not None:
                return self._top_concepts_cache

        U = retriever.lsi.factors.U
        S = retriever.lsi.singular_values
        vocab = retriever.vectorizer.vocab
        total_sq = float(np.sum(S ** 2)) or 1.0
        count = min(n_concepts, retriever.lsi.rank)

        concepts = []
        for i in range(count):
            col = U[:, i]
            top_pos_idx = np.argsort(-col)[:n_terms]
            top_neg_idx = np.argsort(col)[:n_terms]
            pos_terms = [{"term": vocab[j], "weight": round(float(col[j]), 4)} for j in top_pos_idx if col[j] > 0]
            neg_terms = [{"term": vocab[j], "weight": round(float(col[j]), 4)} for j in top_neg_idx if col[j] < 0]
            concepts.append(
                {
                    "concept": i + 1,
                    "singular_value": round(float(S[i]), 4),
                    "energy_share_pct": round(float((S[i] ** 2) / total_sq * 100.0), 3),
                    "positive_terms": pos_terms,
                    "negative_terms": neg_terms,
                }
            )
        with self._lock:
            self._top_concepts_cache = concepts
        return concepts

    def get_svd_diagnostics(self, k: int = config.DEFAULT_K) -> dict[str, Any]:
        retriever = self._require_retriever()
        k = max(1, min(int(k), retriever.lsi.rank))
        report = retriever.lsi.dimension_report(k)
        left_err, right_err = self._get_orthogonality(retriever)

        S = retriever.lsi.singular_values
        cum_energy = retriever.lsi.cumulative_energy()
        total_sq = float(np.sum(S ** 2))
        suffix_sq = np.maximum(0.0, total_sq - np.cumsum(S ** 2))
        frob_curve = np.sqrt(suffix_sq)

        indices = _sample_curve_indices(len(S), k)
        scree_points = [
            {
                "i": idx,
                "sigma": round(float(S[idx - 1]), 4),
                "cumulative_energy": round(float(cum_energy[idx - 1]), 2),
                "frobenius_error": round(float(frob_curve[idx - 1]), 4),
            }
            for idx in indices
        ]

        return {
            "k": k,
            "dimensions": {
                "A": list(report["A"]),
                "U_k": list(report["U_k"]),
                "Sigma_k": list(report["Sigma_k"]),
                "V_k_T": list(report["V_k^T"]),
                "rank_r": int(report["rank_r"]),
            },
            "metrics": {
                "energy_percent": float(report["energi_persen"]),
                "frobenius_error": float(report["galat_frobenius"]),
                "orthogonality_U": f"{left_err:.2e}",
                "orthogonality_V": f"{right_err:.2e}",
                "sigma_1": round(float(S[0]), 4),
                "sigma_k": round(float(S[k - 1]), 4),
                "condition_ratio": round(float(S[0] / max(S[k - 1], 1e-12)), 2),
                "compression_ratio": round(
                    float((report["A"][0] * report["A"][1]) / max(1, k * (report["A"][0] + report["A"][1] + 1))),
                    2,
                ),
            },
            "curve": scree_points,
            "top_concepts": self._get_top_concepts(retriever),
        }

    # ------------------------------------------------------------------
    # Evaluation & k-Sensitivity Lab
    # ------------------------------------------------------------------
    def list_benchmark_queries(self) -> list[dict[str, Any]]:
        return load_eval_queries_flexible(self.queries_path)

    def run_evaluation(
        self,
        *,
        ks: list[int] | None = None,
        top_n: int = config.DEFAULT_TOP_N,
        category: str = "",
        limit: int | None = None,
        custom_queries: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        retriever = self._require_retriever()
        t0 = time.perf_counter()

        if custom_queries:
            eval_queries = [
                EvalQuery(
                    query=str(item["query"]).strip(),
                    target_category=str(item.get("target_category", "UNLABELED")).strip().upper(),
                )
                for item in custom_queries
                if str(item.get("query", "")).strip()
            ]
        else:
            loaded = load_eval_queries_flexible(self.queries_path)
            cat_filter = category.strip().upper() if category and category != "ALL" else ""
            if cat_filter:
                loaded = [q for q in loaded if q["target_category"] == cat_filter]
            if limit and limit > 0:
                loaded = loaded[:limit]
            eval_queries = [
                EvalQuery(query=item["query"], target_category=item["target_category"], note=item.get("note", ""))
                for item in loaded
            ]

        if not eval_queries:
            raise ValueError("No evaluation queries matched the current selection.")

        raw_ks = ks if ks else list(config.K_SWEEP)
        valid_ks = sorted({int(kv) for kv in raw_ks if 1 <= int(kv) <= retriever.lsi.rank})
        if not valid_ks:
            valid_ks = [min(config.DEFAULT_K, retriever.lsi.rank)]
        top_n = max(1, min(int(top_n), len(retriever.documents), 50))

        results_df = evaluation.evaluate(retriever, eval_queries, valid_ks, top_n)
        summary_df = evaluation.summarize(results_df, top_n)
        sensitivity_df = evaluation.sensitivity(retriever, summary_df)

        vsm_row = summary_df[summary_df["method"] == "VSM"].iloc[0].to_dict()
        lsi_rows = sensitivity_df.to_dict(orient="records")
        best_lsi = max(lsi_rows, key=lambda r: float(r["MAP"])) if lsi_rows else None

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return {
            "n_queries": len(eval_queries),
            "top_n": top_n,
            "ks": valid_ks,
            "elapsed_ms": elapsed_ms,
            "vsm_baseline": {
                "precision": float(vsm_row[f"P@{top_n}"]),
                "map": float(vsm_row["MAP"]),
                "mrr": float(vsm_row["MRR"]),
            },
            "best_lsi": best_lsi,
            "summary": summary_df.to_dict(orient="records"),
            "sensitivity": lsi_rows,
            "per_query": results_df.round(4).to_dict(orient="records"),
        }

    # ------------------------------------------------------------------
    # Paper-Ready Exports (LaTeX, Markdown, CSV, 200-DPI PNG)
    # ------------------------------------------------------------------
    def export_search_table(
        self, query: str, *, k: int, top_n: int, mode: str, fmt: str
    ) -> tuple[str, str, str]:
        retriever = self._require_retriever()
        k = max(1, min(int(k), retriever.lsi.rank))
        top_n = max(1, min(int(top_n), len(retriever.documents), 50))
        if mode == "both":
            frame = retriever.compare(query, k, top_n)
        else:
            frame = retriever.hits_to_frame(
                retriever.search(query, mode, k if mode == MODE_LSI else None, top_n)
            )
        return self._serialize_frame(
            frame,
            fmt=fmt,
            name="search_results",
            caption=f'Hasil pencarian untuk query "{query}" (k={k}, mode={mode})',
        )

    def export_eval_table(
        self, rows: list[dict[str, Any]], *, table_name: str, caption: str, fmt: str
    ) -> tuple[str, str, str]:
        frame = pd.DataFrame(rows)
        return self._serialize_frame(frame, fmt=fmt, name=table_name, caption=caption)

    @staticmethod
    def _serialize_frame(frame: pd.DataFrame, *, fmt: str, name: str, caption: str) -> tuple[str, str, str]:
        fmt = fmt.lower()
        if fmt == "csv":
            return frame.to_csv(index=False), "text/csv; charset=utf-8", f"{name}.csv"
        if fmt == "md":
            return exporter.to_markdown(frame) + "\n", "text/markdown; charset=utf-8", f"{name}.md"
        if fmt == "tex":
            return (
                exporter.to_latex(frame, caption=caption, label=f"tab:{name}") + "\n",
                "application/x-tex; charset=utf-8",
                f"{name}.tex",
            )
        raise ValueError(f"Unsupported export format: {fmt}")

    def render_chart_png(
        self,
        chart_type: str,
        *,
        k: int = config.DEFAULT_K,
        query: str = "",
        top_n: int = 5,
    ) -> bytes:
        retriever = self._require_retriever()
        k = max(1, min(int(k), retriever.lsi.rank))
        fig, ax = plt.subplots(figsize=(6.8, 4.2))

        if chart_type == "scree":
            sv = retriever.lsi.singular_values
            ax.plot(np.arange(1, len(sv) + 1), sv, "-", linewidth=1.8, color="#1d4ed8")
            ax.axvline(k, linestyle="--", color="#dc2626", label=f"k = {k}")
            ax.set(xlabel="Indeks Singular (i)", ylabel=r"Nilai Singular $\sigma_i$", title="Scree Plot Nilai Singular SVD")
            ax.legend()
            ax.grid(alpha=0.3)
        elif chart_type == "energy":
            ce = retriever.lsi.cumulative_energy()
            ax.plot(np.arange(1, len(ce) + 1), ce, "-", linewidth=1.8, color="#0f766e")
            ax.axvline(k, linestyle="--", color="#dc2626", label=f"k = {k} ({ce[k-1]:.2f}%)")
            ax.set(xlabel="Dimensi Ruang Laten (k)", ylabel="Energi Kumulatif (%)", title="Energi Singular yang Dipertahankan")
            ax.legend()
            ax.grid(alpha=0.3)
        elif chart_type == "score_comparison":
            if not query.strip():
                plt.close(fig)
                raise ValueError("Query is required for score_comparison chart.")
            vsm = retriever.scores(query, MODE_VSM)
            lsi = retriever.scores(query, MODE_LSI, k)
            chosen = np.argsort(-lsi, kind="stable")[: max(1, min(top_n, len(lsi)))]
            positions = np.arange(len(chosen))
            ax.bar(positions - 0.19, vsm[chosen], width=0.38, label="VSM (Baseline)", color="#64748b")
            ax.bar(positions + 0.19, lsi[chosen], width=0.38, label=f"SVD-LSI (k={k})", color="#1d4ed8")
            ax.set_xticks(positions)
            ax.set_xticklabels([retriever.doc_ids[j][-22:] for j in chosen], rotation=25, ha="right", fontsize=8)
            ax.set(ylabel="Cosine Similarity", title=f'Perbandingan Skor VSM vs SVD-LSI: "{query}"')
            ax.legend()
            ax.grid(alpha=0.3, axis="y")
        elif chart_type == "score_vs_k":
            if not query.strip():
                plt.close(fig)
                raise ValueError("Query is required for score_vs_k chart.")
            valid_ks = sorted({kv for kv in config.K_SWEEP if 1 <= kv <= retriever.lsi.rank} | {k})
            per_k = {kv: retriever.scores(query, MODE_LSI, kv) for kv in valid_ks}
            chosen = np.argsort(-per_k[k], kind="stable")[: max(1, min(top_n, 5))]
            for j in chosen:
                ax.plot(valid_ks, [per_k[kv][j] for kv in valid_ks], "o-", linewidth=1.6, label=retriever.doc_ids[j][-22:])
            ax.axvline(k, linestyle="--", color="#dc2626", alpha=0.6)
            ax.set(xlabel="Dimensi k", ylabel="Cosine Similarity", title=f'Sensitivitas Skor terhadap k: "{query}"')
            ax.legend(fontsize=7.5)
            ax.grid(alpha=0.3)
        else:
            plt.close(fig)
            raise ValueError(f"Unknown chart_type: {chart_type}")

        fig.tight_layout()
        buf = io.BytesIO()
        fig.savefig(buf, format="png", dpi=200)
        plt.close(fig)
        return buf.getvalue()

    # ------------------------------------------------------------------
    # Background Re-ingest & SVD Rebuild
    # ------------------------------------------------------------------
    def start_rebuild(self, *, min_words: int = config.MIN_NARRATIVE_WORDS) -> dict[str, Any]:
        with self._lock:
            if self._rebuild_status["running"]:
                return dict(self._rebuild_status)
            self._rebuild_status = {
                "running": True,
                "stage": "ingesting",
                "message": "Extracting text from raw PDF database...",
                "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "finished_at": None,
                "error": None,
            }
            self._state = "rebuilding"

        thread = threading.Thread(
            target=self._run_rebuild_worker, kwargs={"min_words": min_words}, daemon=True, name="lsi-rebuild"
        )
        thread.start()
        return dict(self._rebuild_status)

    def _run_rebuild_worker(self, *, min_words: int) -> None:
        t0 = time.perf_counter()
        try:
            documents = ingest_pdfs(self.raw_dir, min_words=min_words)
            overrides = self.db.get_category_overrides()
            if overrides:
                documents = [
                    replace(d, category=overrides[d.doc_id]) if d.doc_id in overrides else d
                    for d in documents
                ]

            if not documents:
                raise RuntimeError("No valid documents could be extracted from raw PDFs.")

            with self._lock:
                self._rebuild_status["stage"] = "saving_dataset"
                self._rebuild_status["message"] = f"Extracted {len(documents)} documents. Building TF-IDF & SVD..."

            save_documents(documents, self.dataset_path)
            retriever, _ = Retriever.load_or_build(
                documents, self.params, self.cache_path, force=True
            )
            self.db.sync_with_filesystem_and_dataset(documents)

            vsm_norms = np.linalg.norm(retriever.matrix, axis=0)
            elapsed = round(time.perf_counter() - t0, 2)
            with self._lock:
                self._retriever = retriever
                self._doc_index = {d.doc_id: i for i, d in enumerate(retriever.documents)}
                self._vsm_doc_norms = vsm_norms
                self._orthogonality_cache = None
                self._top_concepts_cache = None
                self._state = "ready"
                self._error = None
                self._load_time_sec = elapsed
                self._cache_hit = False
                self._index_stale = False
                self._rebuild_status = {
                    "running": False,
                    "stage": "completed",
                    "message": f"Rebuilt SVD index ({len(documents)} docs, rank {retriever.lsi.rank}) in {elapsed}s.",
                    "started_at": self._rebuild_status["started_at"],
                    "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "error": None,
                }
        except Exception as exc:
            logger.exception("Rebuild failed")
            with self._lock:
                self._state = "ready" if self._retriever is not None else "error"
                self._rebuild_status = {
                    "running": False,
                    "stage": "failed",
                    "message": f"Rebuild failed: {exc}",
                    "started_at": self._rebuild_status["started_at"],
                    "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "error": str(exc),
                }
