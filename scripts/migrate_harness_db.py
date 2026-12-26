#!/usr/bin/env python3
"""One-off migration: fd-scraw-harness ``harness.db`` → central ``fd_open_data``.

Copies the curated rows (the non-test discoveries and everything hanging off
them) into the four source-discovery tables the OpenDataMCP ops tools and the
panel funnel read. Idempotent: a discovery already present (same query +
created_at) is reused and its id is mapped rather than duplicated.

Two-step usage (so the same payload can be applied from a cluster pod where
the sqlite file is not mounted)::

    # 1) export from the harness sqlite (local)
    python scripts/migrate_harness_db.py --sqlite data/harness.db \\
        --discoveries 1,2,6 --payload-out /tmp/harness-payload.json

    # 2) apply inside the target environment (DATABASE_URL → fd_open_data)
    python scripts/migrate_harness_db.py --payload-in /tmp/harness-payload.json --apply
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timezone

TABLES = ("discoveries", "candidates", "analyses", "manifests")


def _dt(value):
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo else value
    s = str(value).strip().replace("T", " ")
    if s.endswith("Z"):
        s = s[:-1]
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        return None
    return d.replace(tzinfo=None) if d.tzinfo else d


def _yaml_name(yaml_text):
    try:
        import yaml

        doc = yaml.safe_load(yaml_text or "")
        if isinstance(doc, dict):
            return (doc.get("name") or "").strip() or None
    except Exception:  # noqa: BLE001
        pass
    return None


def build_payload(sqlite_path: str, discovery_ids: list[int]) -> dict:
    conn = sqlite3.connect(sqlite_path)
    conn.row_factory = sqlite3.Row
    try:
        qmarks = ",".join("?" for _ in discovery_ids)
        disclosures = [dict(r) for r in conn.execute(
            f"SELECT * FROM discoveries WHERE id IN ({qmarks}) ORDER BY id", discovery_ids)]
        found = {d["id"] for d in disclosures}
        missing = sorted(set(discovery_ids) - found)
        if missing:
            raise SystemExit(f"discoveries not found in sqlite: {missing}")

        candidates = [dict(r) for r in conn.execute(
            f"SELECT * FROM candidates WHERE discovery_id IN ({qmarks}) ORDER BY id", discovery_ids)]
        analyses = [dict(r) for r in conn.execute(
            f"SELECT * FROM analyses WHERE discovery_id IN ({qmarks}) ORDER BY id", discovery_ids)]
        manifests = [dict(r) for r in conn.execute(
            f"SELECT * FROM manifests WHERE discovery_id IN ({qmarks}) ORDER BY id", discovery_ids)]
    finally:
        conn.close()

    known_candidates = {c["id"] for c in candidates}
    known_analyses = {a["id"] for a in analyses}
    # drop rows whose parent was not exported (defensive FK hygiene)
    analyses = [a for a in analyses if a["candidate_id"] in known_candidates]

    # integration-test fixtures from the harness test suite are not data
    manifests = [m for m in manifests
                 if (m.get("source_name") or "") != "integration-test"]

    for m in manifests:
        if not m.get("source_name"):
            m["source_name"] = _yaml_name(m.get("manifest_yaml"))
        if m.get("analysis_id") is not None and m["analysis_id"] not in known_analyses:
            m["analysis_id"] = None
        if not m.get("updated_at"):
            m["updated_at"] = m.get("created_at")

    return {
        "source": "fd-scraw-harness/harness.db",
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "discoveries": disclosures,
        "candidates": candidates,
        "analyses": analyses,
        "manifests": manifests,
    }


def apply_payload(session, payload: dict) -> dict:
    from fd_open_data_mcp.models import (
        Analysis,
        Candidate,
        Discovery,
        SourceManifest,
    )

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    dmap: dict[int, int] = {}
    cmap: dict[int, int] = {}
    amap: dict[int, int] = {}
    created = {"discoveries": 0, "candidates": 0, "analyses": 0, "manifests": 0}

    for d in payload.get("discoveries", []):
        created_at = _dt(d.get("created_at")) or now
        existing = (session.query(Discovery)
                    .filter(Discovery.query == d["query"],
                            Discovery.created_at == created_at)
                    .first())
        if existing is None:
            existing = Discovery(query=d["query"], query_type=d.get("query_type") or "keyword",
                                 status=d.get("status") or "discovered",
                                 created_at=created_at,
                                 updated_at=_dt(d.get("updated_at")) or created_at)
            session.add(existing)
            session.flush()
            created["discoveries"] += 1
        dmap[d["id"]] = existing.id

    for c in payload.get("candidates", []):
        new_did = dmap.get(c["discovery_id"])
        if new_did is None:
            continue
        created_at = _dt(c.get("created_at")) or now
        existing = (session.query(Candidate)
                    .filter(Candidate.discovery_id == new_did,
                            Candidate.url == c["url"])
                    .first())
        if existing is None:
            existing = Candidate(
                discovery_id=new_did, url=c["url"], title=c.get("title"),
                description=c.get("description"),
                estimated_data_type=c.get("estimated_data_type"),
                score=c.get("score"), created_at=created_at,
                coverage_status=c.get("coverage_status"),
                coverage_details=c.get("coverage_details"),
                adjusted_score=c.get("adjusted_score"))
            session.add(existing)
            session.flush()
            created["candidates"] += 1
        cmap[c["id"]] = existing.id

    for a in payload.get("analyses", []):
        new_cid = cmap.get(a["candidate_id"])
        if new_cid is None:
            continue
        existing = (session.query(Analysis)
                    .filter(Analysis.candidate_id == new_cid,
                            Analysis.page_url == a["page_url"])
                    .first())
        if existing is None:
            existing = Analysis(
                candidate_id=new_cid, discovery_id=dmap[a["discovery_id"]],
                page_url=a["page_url"], page_title=a.get("page_title"),
                dom_snapshot=a.get("dom_snapshot"), api_endpoints=a.get("api_endpoints"),
                data_tables=a.get("data_tables"), download_links=a.get("download_links"),
                forms=a.get("forms"), raw_analysis=a.get("raw_analysis"),
                status=a.get("status") or "completed",
                created_at=_dt(a.get("created_at")) or now)
            session.add(existing)
            session.flush()
            created["analyses"] += 1
        amap[a["id"]] = existing.id

    for m in payload.get("manifests", []):
        new_did = dmap.get(m["discovery_id"])
        if new_did is None:
            continue
        name = m.get("source_name") or _yaml_name(m.get("manifest_yaml"))
        existing = (session.query(SourceManifest)
                    .filter(SourceManifest.discovery_id == new_did,
                            SourceManifest.source_name == name,
                            SourceManifest.manifest_yaml == m["manifest_yaml"])
                    .first())
        if existing is None:
            created_at = _dt(m.get("created_at")) or now
            existing = SourceManifest(
                discovery_id=new_did,
                analysis_id=amap.get(m.get("analysis_id")) if m.get("analysis_id") else None,
                manifest_yaml=m["manifest_yaml"], source_name=name,
                model_used=m.get("model_used"), status=m.get("status") or "draft",
                validation_error=m.get("validation_error"),
                created_at=created_at,
                updated_at=_dt(m.get("updated_at")) or created_at)
            session.add(existing)
            session.flush()
            created["manifests"] += 1

    # keep PG sequences ahead of the explicit-id rows we inserted via ORM
    try:
        for table in TABLES:
            session.execute(
                __import__("sqlalchemy").text(
                    f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), "
                    f"COALESCE((SELECT MAX(id) FROM {table}), 1))"))
    except Exception as exc:  # noqa: BLE001 - sqlite tests have no sequences
        print(f"sequence sync skipped: {exc}", file=sys.stderr)

    session.commit()
    return {"created": created,
            "map": {"discoveries": dmap, "candidates": cmap, "analyses": amap}}


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--sqlite")
    p.add_argument("--discoveries", default="1,2,6")
    p.add_argument("--payload-out")
    p.add_argument("--payload-in")
    p.add_argument("--apply", action="store_true")
    args = p.parse_args(argv)

    payload = None
    if args.sqlite:
        ids = [int(x) for x in args.discoveries.split(",") if x.strip()]
        payload = build_payload(args.sqlite, ids)
        if args.payload_out:
            with open(args.payload_out, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
    if args.payload_in:
        payload = json.load(open(args.payload_in, encoding="utf-8"))
    if payload is None:
        p.error("need --sqlite or --payload-in")
    if not args.apply:
        print(json.dumps({
            "discoveries": [d["id"] for d in payload["discoveries"]],
            "candidates": len(payload["candidates"]),
            "analyses": len(payload["analyses"]),
            "manifests": [(m["id"], m.get("source_name"), m.get("status"))
                          for m in payload["manifests"]],
        }, ensure_ascii=False, indent=2))
        return 0

    from fd_open_data_mcp.db import get_database

    s = get_database().get_session()
    try:
        out = apply_payload(s, payload)
    finally:
        s.close()
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())