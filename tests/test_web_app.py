from __future__ import annotations

import io
import json
import time
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pytest
from fastapi.testclient import TestClient

from lsi.io.loader import save_documents
from lsi.schemas import Document
from web.app import create_app
from web.engine import LSIEngineService


def _make_pdf_bytes(text: str) -> bytes:
    """Create a valid text-extractable PDF in memory using matplotlib's PDF backend."""
    fig = plt.figure(figsize=(8.27, 11.69))
    fig.text(0.08, 0.88, text, fontsize=11, wrap=True, va="top")
    buf = io.BytesIO()
    fig.savefig(buf, format="pdf")
    plt.close(fig)
    return buf.getvalue()


@pytest.fixture()
def web_client(tmp_path: Path) -> TestClient:
    raw_dir = tmp_path / "raw"
    (raw_dir / "2023").mkdir(parents=True)
    (raw_dir / "2024").mkdir(parents=True)

    pdf1 = raw_dir / "2023" / "engine_incident.pdf"
    pdf1.write_bytes(
        _make_pdf_bytes(
            "Date: 12 May 2023 Type: Boeing 737 Phase: Climb "
            "Narrative: Severe powerplant turbine engine failure occurred during climb after bird strike ingestion."
        )
    )
    pdf2 = raw_dir / "2024" / "runway_excursion.pdf"
    pdf2.write_bytes(
        _make_pdf_bytes(
            "Date: 04 Jan 2024 Type: Airbus A320 Phase: Landing "
            "Narrative: The aircraft overran the wet runway pavement during rollout and collapsed the nose landing gear."
        )
    )
    pdf3 = raw_dir / "2024" / "weather_windshear.pdf"
    pdf3.write_bytes(
        _make_pdf_bytes(
            "Date: 18 Aug 2024 Type: ATR 72 Phase: Approach "
            "Narrative: Strong microburst windshear and heavy thunderstorm turbulence on final approach caused a hard landing."
        )
    )

    docs = [
        Document(
            doc_id="ASN-2023-engine-incident",
            date="2023-05-12",
            aircraft_type="Boeing 737",
            phase="Climb",
            category="ENGINE",
            narrative="Severe powerplant turbine engine failure occurred during climb after bird strike ingestion.",
        ),
        Document(
            doc_id="ASN-2024-runway-excursion",
            date="2024-01-04",
            aircraft_type="Airbus A320",
            phase="Landing",
            category="RUNWAY",
            narrative="The aircraft overran the wet runway pavement during rollout and collapsed the nose landing gear.",
        ),
        Document(
            doc_id="ASN-2024-weather-windshear",
            date="2024-08-18",
            aircraft_type="ATR 72",
            phase="Approach",
            category="WEATHER",
            narrative="Strong microburst windshear and heavy thunderstorm turbulence on final approach caused a hard landing.",
        ),
    ]
    dataset_path = tmp_path / "processed" / "dataset_asn.csv"
    cache_path = tmp_path / "processed" / "index_cache.npz"
    queries_path = tmp_path / "eval" / "queries.json"
    queries_path.parent.mkdir(parents=True, exist_ok=True)
    queries_path.write_text(
        json.dumps(
            [
                {"id": 1, "query": "powerplant turbine failure", "target_category": "ENGINE"},
                {"id": 2, "query": "wet runway landing gear", "target_category": "RUNWAY"},
                {"id": 3, "query": "windshear microburst approach", "target_category": "WEATHER"},
            ]
        ),
        encoding="utf-8",
    )
    save_documents(docs, dataset_path)

    engine = LSIEngineService(
        raw_dir=raw_dir,
        dataset_path=dataset_path,
        cache_path=cache_path,
        queries_path=queries_path,
        db_path=tmp_path / "processed" / "pdf_db.sqlite3",
        assets_cache_dir=tmp_path / "web_cache" / "images",
    )
    engine.load_sync()
    app = create_app(engine, auto_load=False)
    return TestClient(app)


def test_index_and_status(web_client: TestClient):
    res_home = web_client.get("/")
    assert res_home.status_code == 200
    assert "Aviation Accident SVD-LSI Portal" in res_home.text

    status = web_client.get("/api/status").json()
    assert status["state"] == "ready"
    assert status["corpus"]["n_docs"] == 3
    assert status["pdf_db"]["total_pdfs"] == 3


def test_search_charts_inspector_and_exports(web_client: TestClient):
    res = web_client.post(
        "/api/search",
        json={"query": "powerplant turbine xyzunknown", "k": 2, "top_n": 3, "mode": "both"},
    )
    assert res.status_code == 200
    data = res.json()
    assert data["results"][0]["doc_id"] == "ASN-2023-engine-incident"
    assert data["results"][0]["has_pdf"] is True
    assert "xyzunknown" in data["inspection"]["oov_terms"]
    assert len(data["charts"]["score_comparison"]) == 3
    assert len(data["charts"]["latent_projection"]["points"]) == 3

    for fmt in ("tex", "md", "csv"):
        exp = web_client.get(f"/api/search/export?query=powerplant&k=2&top_n=3&mode=both&fmt={fmt}")
        assert exp.status_code == 200
        assert len(exp.text) > 10

    for chart_type in ("scree", "energy", "score_comparison", "score_vs_k"):
        img = web_client.get(f"/api/charts/{chart_type}.png?k=2&query=powerplant&top_n=3")
        assert img.status_code == 200
        assert img.headers["content-type"] == "image/png"
        assert img.content[:8] == b"\x89PNG\r\n\x1a\n"


def test_pdf_database_upload_preview_update_rebuild_delete(web_client: TestClient):
    listing = web_client.get("/api/pdfs").json()
    assert listing["total"] == 3

    # Inline PDF preview
    pdf_resp = web_client.get("/api/pdfs/ASN-2023-engine-incident/file")
    assert pdf_resp.status_code == 200
    assert pdf_resp.headers["content-type"] == "application/pdf"
    assert pdf_resp.content.startswith(b"%PDF")

    # Images endpoint
    imgs = web_client.get("/api/pdfs/ASN-2023-engine-incident/images")
    assert imgs.status_code == 200
    assert "images" in imgs.json()

    # Reject non-PDF
    bad = web_client.post(
        "/api/pdfs/upload",
        files=[("files", ("notes.txt", b"not a pdf", "text/plain"))],
        data={"year": "2025", "category": "AUTO"},
    )
    assert bad.status_code == 200
    assert bad.json()["rejected"] == 1

    # Upload valid PDF
    new_pdf = _make_pdf_bytes(
        "Date: 09 Nov 2025 Type: Cessna Caravan Phase: Approach "
        "Narrative: Controlled flight into terrain near a steep mountain ridge in poor visibility during instrument approach."
    )
    up = web_client.post(
        "/api/pdfs/upload",
        files=[("files", ("cfit_mountain.pdf", new_pdf, "application/pdf"))],
        data={"year": "2025", "category": "CFIT"},
    )
    assert up.status_code == 200
    up_data = up.json()
    assert up_data["uploaded"] == 1
    new_doc_id = up_data["items"][0]["doc_id"]
    assert up_data["items"][0]["category"] == "CFIT"

    # Update category metadata
    patch = web_client.patch(f"/api/pdfs/{new_doc_id}", json={"category": "WEATHER"})
    assert patch.status_code == 200
    assert patch.json()["category"] == "WEATHER"

    # Rebuild SVD index in background and wait until completed
    reb = web_client.post("/api/index/rebuild")
    assert reb.status_code == 200
    for _ in range(50):
        st = web_client.get("/api/status").json()
        if not st["rebuild"]["running"] and st["state"] == "ready":
            break
        time.sleep(0.1)
    assert st["corpus"]["n_docs"] == 4

    # Search should now find the uploaded PDF
    sr = web_client.post("/api/search", json={"query": "mountain ridge terrain", "k": 3, "top_n": 3}).json()
    assert sr["results"][0]["doc_id"] == new_doc_id
    assert sr["results"][0]["category"] == "WEATHER"

    # Delete uploaded PDF
    dl = web_client.delete(f"/api/pdfs/{new_doc_id}")
    assert dl.status_code == 200
    assert dl.json()["deleted"] is True
    assert web_client.get(f"/api/pdfs/{new_doc_id}/file").status_code == 404


def test_svd_diagnostics_and_eval_lab(web_client: TestClient):
    diag = web_client.get("/api/diagnostics/svd?k=2")
    assert diag.status_code == 200
    d = diag.json()
    assert d["k"] == 2
    assert d["dimensions"]["rank_r"] >= 2
    assert len(d["top_concepts"]) >= 2

    ev = web_client.post("/api/eval/run", json={"ks": [1, 2, 3], "top_n": 2})
    assert ev.status_code == 200
    ev_data = ev.json()
    assert ev_data["n_queries"] == 3
    assert len(ev_data["sensitivity"]) >= 2

    exp = web_client.post(
        "/api/eval/export",
        json={"rows": ev_data["summary"], "table_name": "metrik_ringkasan", "fmt": "tex"},
    )
    assert exp.status_code == 200
    assert r"\begin{table}" in exp.text
