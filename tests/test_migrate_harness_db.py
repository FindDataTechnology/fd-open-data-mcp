"""harness.db → central migration script (payload build + idempotent apply)."""
from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

from fd_open_data_mcp.models import Analysis, Candidate, Discovery, SourceManifest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "migrate_harness_db.py"


def _load():
    spec = importlib.util.spec_from_file_location("migrate_harness_db", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _sqlite(tmp_path):
    p = tmp_path / "harness.db"
    c = sqlite3.connect(p)
    c.executescript("""
    CREATE TABLE discoveries (id INTEGER PRIMARY KEY, query TEXT, query_type TEXT,
      status TEXT, created_at TEXT, updated_at TEXT);
    CREATE TABLE candidates (id INTEGER PRIMARY KEY, discovery_id INTEGER, url TEXT,
      title TEXT, description TEXT, estimated_data_type TEXT, score INTEGER,
      created_at TEXT, coverage_status TEXT, coverage_details TEXT, adjusted_score INTEGER);
    CREATE TABLE analyses (id INTEGER PRIMARY KEY, candidate_id INTEGER,
      discovery_id INTEGER, page_url TEXT, page_title TEXT, dom_snapshot TEXT,
      api_endpoints TEXT, data_tables TEXT, download_links TEXT, forms TEXT,
      raw_analysis TEXT, status TEXT, created_at TEXT);
    CREATE TABLE manifests (id INTEGER PRIMARY KEY, discovery_id INTEGER,
      analysis_id INTEGER, manifest_yaml TEXT, source_name TEXT, model_used TEXT,
      status TEXT, validation_error TEXT, created_at TEXT, updated_at TEXT);
    """)
    c.execute("INSERT INTO discoveries VALUES (2,'China GDP','keyword','discovered',"
              "'2026-07-29 13:36:11.872134','2026-07-29 13:36:11.876664')")
    c.execute("INSERT INTO discoveries VALUES (9,'junk','keyword','pending',"
              "'2026-08-02 11:28:30.897021','2026-08-02 11:28:30.897023')")
    c.execute("INSERT INTO candidates VALUES (2,2,'https://data.stats.gov.cn/x','NBS GDP',"
              "NULL,NULL,90,'2026-07-29 13:36:11.875007','new',NULL,90)")
    c.execute("INSERT INTO candidates VALUES (3,2,'https://ceic.example/gdp','CEIC',"
              "NULL,NULL,80,'2026-07-29 13:36:11.875011','new',NULL,80)")
    c.execute("INSERT INTO analyses VALUES (1,2,2,'https://data.stats.gov.cn/x','t',"
              "'<html>','[]',NULL,NULL,NULL,NULL,'completed','2026-07-29 13:36:41.682527')")
    c.execute("INSERT INTO manifests VALUES (1,2,1,'version: \"1\"\nname: nbs-gdp\n',NULL,"
              "'deepseek-chat','approved',NULL,'2026-07-29 13:36:58.138267',NULL)")
    c.execute("INSERT INTO manifests VALUES (3,2,NULL,'name: junk', 'junk','x','draft',"
              "NULL,'2026-07-31 20:03:38.932324',NULL)")
    c.commit()
    c.close()
    return str(p)


def test_build_and_apply_idempotent(tmp_path, session):
    mod = _load()
    payload = mod.build_payload(_sqlite(tmp_path), [2])
    # only discovery 2 is exported; manifest without source_name gets YAML name;
    # manifest updated_at falls back to created_at
    assert [d["id"] for d in payload["discoveries"]] == [2]
    assert len(payload["candidates"]) == 2
    assert len(payload["analyses"]) == 1
    by_id = {m["id"]: m for m in payload["manifests"]}
    assert by_id[1]["source_name"] == "nbs-gdp"
    assert by_id[1]["updated_at"] == "2026-07-29 13:36:58.138267"

    out = mod.apply_payload(session, payload)
    assert out["created"] == {"discoveries": 1, "candidates": 2, "analyses": 1, "manifests": 2}
    old_did = 2
    new_did = out["map"]["discoveries"][old_did]
    d = session.get(Discovery, new_did)
    assert d.query == "China GDP" and d.created_at.isoformat() == "2026-07-29T13:36:11.872134"
    m = session.query(SourceManifest).filter_by(discovery_id=new_did, status="approved").one()
    assert m.source_name == "nbs-gdp" and m.analysis_id is not None
    a = session.query(Analysis).filter_by(discovery_id=new_did).one()
    assert a.page_url == "https://data.stats.gov.cn/x"

    # replay → no new rows, same id map
    out2 = mod.apply_payload(session, payload)
    assert out2["created"] == {"discoveries": 0, "candidates": 0, "analyses": 0, "manifests": 0}
    assert out2["map"]["discoveries"][old_did] == new_did
    assert session.query(Discovery).count() == 1
    assert session.query(Candidate).count() == 2


def test_missing_discovery_rejected(tmp_path):
    mod = _load()
    try:
        mod.build_payload(_sqlite(tmp_path), [2, 999])
    except SystemExit as exc:
        assert "999" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected SystemExit")