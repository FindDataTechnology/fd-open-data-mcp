"""Reversible merge of stock entity alias twins (``code#<id>`` -> bare ``code``).

An obsolete crawler registered some listed companies twice: a bare code and an
alias ``code#<id>``. Reads already union both sides
(``fd_open_data_mcp.entities.aliases``); this script moves the stored rows onto
the bare-code entity in reversible batches.

Every batch:
  1. writes a full JSON snapshot of every affected row BEFORE changing anything
     (the backup a rollback restores from);
  2. records each moved/dropped row in ``entity_alias_merge_ledger`` with its
     original entity id;
  3. never deletes an ``entities`` row — the alias is only marked deprecated in
     ``metadata_json`` (``deprecated``/``merged_into``/``merge_batch_id``).

Usage:
    python scripts/merge_stock_entity_aliases.py --dry-run
    python scripts/merge_stock_entity_aliases.py --apply --snapshot-dir /tmp/alias-merge
    python scripts/merge_stock_entity_aliases.py --rollback <batch_id>

The database comes from ``FD_OPEN_DATA_MCP_DATABASE_URL`` unless
``--database-url`` is given.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

# (table, id column, one or more entity columns, conflict-key columns)
TABLES = (
    ("semantic_observations", "id", ["entity_id"],
     ["concept_id", "entity_type", "date", "granularity", "source_used"]),
    ("entity_source_identifiers", "id", ["entity_id"], ["entity_type", "source"]),
    ("entity_embeddings", "id", ["entity_id"], ["model"]),
)

LEDGER_DDL = """
CREATE TABLE IF NOT EXISTS entity_alias_merge_batches (
    batch_id VARCHAR(64) PRIMARY KEY,
    snapshot_path VARCHAR(512),
    created_at TIMESTAMP,
    rolled_back_at TIMESTAMP
)
"""
LEDGER_ROWS_DDL = """
CREATE TABLE IF NOT EXISTS entity_alias_merge_ledger (
    batch_id VARCHAR(64) NOT NULL,
    table_name VARCHAR(64) NOT NULL,
    row_id BIGINT NOT NULL,
    column_name VARCHAR(32) NOT NULL,
    from_entity_id BIGINT NOT NULL,
    to_entity_id BIGINT NOT NULL,
    action VARCHAR(16) NOT NULL,
    PRIMARY KEY (batch_id, table_name, row_id, column_name)
)
"""


def _engine(url: str | None) -> Engine:
    url = url or os.environ.get("FD_OPEN_DATA_MCP_DATABASE_URL")
    if not url:
        raise SystemExit("set FD_OPEN_DATA_MCP_DATABASE_URL or pass --database-url")
    return create_engine(url)


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _pairs(conn) -> list[dict]:
    """Alias entity id -> bare-code entity id, for stock twins only.

    Computed in Python so the script runs on SQLite as well as Postgres
    (``split_part`` is Postgres-only).
    """
    rows = conn.execute(text(
        "SELECT id, code FROM entities WHERE entity_type = 'stock' AND code LIKE '%#%'"
    )).all()
    bare = {r[1]: int(r[0]) for r in conn.execute(text(
        "SELECT id, code FROM entities WHERE entity_type = 'stock' AND code NOT LIKE '%#%'"
    )).all()}
    out = []
    for eid, code in rows:
        base = str(code).split("#", 1)[0]
        if base in bare:
            out.append({"alias_id": int(eid), "alias_code": code,
                        "target_id": bare[base], "target_code": base})
    return sorted(out, key=lambda p: p["alias_id"])


def _in_list(ids) -> str:
    """SQL literal ``(1,2,3)`` for integer ids (never user input)."""
    return "(" + ",".join(str(int(i)) for i in ids) + ")"


def _ensure_ledger(conn) -> None:
    conn.execute(text(LEDGER_DDL))
    conn.execute(text(LEDGER_ROWS_DDL))


def _dump(conn, sql: str, params: dict) -> list[dict]:
    return [dict(r._mapping) for r in conn.execute(text(sql), params).all()]


def _snapshot(conn, pairs: list[dict], path: Path) -> dict:
    """Full copy of every row this batch will touch, written before any write."""
    alias_ids = [p["alias_id"] for p in pairs]
    data: dict = {"pairs": pairs, "rows": {}}
    if not alias_ids:
        return data
    ids = tuple(alias_ids)
    placeholders = ",".join(str(int(i)) for i in ids)  # integers, not user input
    data["rows"]["entities"] = _dump(
        conn, f"SELECT id, entity_type, code, metadata_json FROM entities WHERE id IN ({placeholders})", {})
    data["rows"]["semantic_observations"] = _dump(
        conn, f"SELECT * FROM semantic_observations WHERE entity_id IN ({placeholders})", {})
    data["rows"]["entity_source_identifiers"] = _dump(
        conn, f"SELECT * FROM entity_source_identifiers WHERE entity_id IN ({placeholders})", {})
    data["rows"]["entity_embeddings"] = _dump(
        conn, f"SELECT * FROM entity_embeddings WHERE entity_id IN ({placeholders})", {})
    data["rows"]["entity_relationships"] = _dump(
        conn, f"SELECT * FROM entity_relationships WHERE source_id IN ({placeholders}) "
              f"OR target_id IN ({placeholders})", {})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, default=str, ensure_ascii=False))
    return data


def _row_exists(conn, table: str, conflict_cols: list[str], row: dict, new_values: dict) -> bool:
    where = " AND ".join(f"{c} = :c{i}" for i, c in enumerate(conflict_cols))
    params = {f"c{i}": new_values.get(c, row.get(c)) for i, c in enumerate(conflict_cols)}
    params["xid"] = row["id"]
    return conn.execute(text(
        f"SELECT 1 FROM {table} WHERE {where} AND id <> :xid LIMIT 1"), params).first() is not None


def _record(conn, batch_id: str, table: str, row_id: int, column: str,
            frm: int, to: int, action: str) -> None:
    conn.execute(text(
        "INSERT INTO entity_alias_merge_ledger "
        "(batch_id, table_name, row_id, column_name, from_entity_id, to_entity_id, action) "
        "VALUES (:b, :t, :r, :c, :f, :to, :a)"),
        {"b": batch_id, "t": table, "r": int(row_id), "c": column,
         "f": int(frm), "to": int(to), "a": action})


def apply(engine: Engine, snapshot_dir: Path) -> dict:
    batch_id = f"alias-merge-{datetime.now(timezone.utc):%Y%m%d%H%M%S}-{uuid4().hex[:8]}"
    snap_path = snapshot_dir / f"{batch_id}.json"
    stats = {"batch_id": batch_id, "pairs": 0, "moved": 0, "dropped": 0}
    with engine.begin() as conn:
        _ensure_ledger(conn)
        pairs = _pairs(conn)
        stats["pairs"] = len(pairs)
        if not pairs:
            return stats
        _snapshot(conn, pairs, snap_path)
        conn.execute(text(
            "INSERT INTO entity_alias_merge_batches (batch_id, snapshot_path, created_at) "
            "VALUES (:b, :p, :c)"), {"b": batch_id, "p": str(snap_path), "c": _now()})

        by_alias = {p["alias_id"]: p for p in pairs}
        ids_sql = _in_list(by_alias)
        for table, id_col, entity_cols, conflict_cols in TABLES:
            rows = conn.execute(text(
                f"SELECT * FROM {table} WHERE entity_id IN {ids_sql}")).all()
            for raw in rows:
                row = dict(raw._mapping)
                alias_id = int(row["entity_id"])
                target_id = by_alias[alias_id]["target_id"]
                new_values = dict(row)
                new_values["entity_id"] = target_id
                if _row_exists(conn, table, conflict_cols, row, new_values):
                    # Target already holds this point: keep it (insert-only policy).
                    _record(conn, batch_id, table, row[id_col], entity_cols[0],
                            alias_id, target_id, "dropped")
                    conn.execute(text(f"DELETE FROM {table} WHERE {id_col} = :i"),
                                 {"i": row[id_col]})
                    stats["dropped"] += 1
                else:
                    _record(conn, batch_id, table, row[id_col], entity_cols[0],
                            alias_id, target_id, "moved")
                    conn.execute(text(
                        f"UPDATE {table} SET entity_id = :to WHERE {id_col} = :i"),
                        {"to": target_id, "i": row[id_col]})
                    stats["moved"] += 1

        # Relationships: two entity columns; map each side, drop on conflict.
        rels = conn.execute(text(
            f"SELECT * FROM entity_relationships WHERE source_id IN {ids_sql} "
            f"OR target_id IN {ids_sql}")).all()
        for raw in rels:
            row = dict(raw._mapping)
            new = dict(row)
            changed = False
            for col in ("source_id", "target_id"):
                if int(row[col]) in by_alias:
                    new[col] = by_alias[int(row[col])]["target_id"]
                    changed = True
            if not changed:
                continue
            if _row_exists(conn, "entity_relationships",
                           ["source_id", "relation_type", "target_id", "valid_from"], row, new):
                for col in ("source_id", "target_id"):
                    if int(row[col]) in by_alias:
                        _record(conn, batch_id, "entity_relationships", row["id"], col,
                                int(row[col]), by_alias[int(row[col])]["target_id"], "dropped")
                conn.execute(text("DELETE FROM entity_relationships WHERE id = :i"),
                             {"i": row["id"]})
                stats["dropped"] += 1
            else:
                conn.execute(text(
                    "UPDATE entity_relationships SET source_id = :s, target_id = :t "
                    "WHERE id = :i"), {"s": new["source_id"], "t": new["target_id"], "i": row["id"]})
                for col in ("source_id", "target_id"):
                    if int(row[col]) in by_alias:
                        _record(conn, batch_id, "entity_relationships", row["id"], col,
                                int(row[col]), by_alias[int(row[col])]["target_id"], "moved")
                stats["moved"] += 1

        # Deprecate the alias entity (never delete the row). Uses the ORM table
        # so the JSONB metadata type round-trips on both Postgres and SQLite.
        from fd_open_data_mcp.models import Entity

        ent = Entity.__table__
        for p in pairs:
            row = conn.execute(ent.select().where(ent.c.id == p["alias_id"])).first()
            meta = dict(row.metadata_json or {}) if row is not None else {}
            meta.update({"deprecated": True, "merged_into": p["target_id"],
                         "merge_batch_id": batch_id})
            conn.execute(ent.update().where(ent.c.id == p["alias_id"])
                         .values(metadata_json=meta))
    return stats


def rollback(engine: Engine, batch_id: str) -> dict:
    stats = {"batch_id": batch_id, "restored": 0, "reinserted": 0}
    with engine.begin() as conn:
        _ensure_ledger(conn)
        batch = conn.execute(text(
            "SELECT snapshot_path FROM entity_alias_merge_batches WHERE batch_id = :b"),
            {"b": batch_id}).first()
        if batch is None:
            raise SystemExit(f"unknown batch {batch_id}")
        snap = json.loads(Path(batch[0]).read_text())
        ledger = conn.execute(text(
            "SELECT table_name, row_id, column_name, from_entity_id, action "
            "FROM entity_alias_merge_ledger WHERE batch_id = :b"), {"b": batch_id}).all()
        for table, row_id, column, frm, action in ledger:
            if action == "moved":
                conn.execute(text(f"UPDATE {table} SET {column} = :f WHERE id = :i"),
                             {"f": int(frm), "i": int(row_id)})
                stats["restored"] += 1
        for table, rows in snap.get("rows", {}).items():
            if table == "entities":
                from fd_open_data_mcp.models import Entity

                ent = Entity.__table__
                for r in rows:
                    meta = r.get("metadata_json")
                    if isinstance(meta, str):
                        meta = json.loads(meta) if meta else None
                    conn.execute(ent.update().where(ent.c.id == r["id"])
                                 .values(metadata_json=meta))
                continue
            dropped = {(t, rid) for (t, rid, _c, _f, a) in ledger
                       if t == table and a == "dropped"}
            for r in rows:
                key = (table, r["id"])
                if key not in dropped:
                    continue
                cols = ", ".join(r)
                vals = ", ".join(f":v{i}" for i in range(len(r)))
                params = {f"v{i}": v for i, v in enumerate(r.values())}
                conn.execute(text(
                    f"INSERT INTO {table} ({cols}) VALUES ({vals}) "
                    "ON CONFLICT DO NOTHING"), params)
                stats["reinserted"] += 1
        conn.execute(text(
            "UPDATE entity_alias_merge_batches SET rolled_back_at = :c WHERE batch_id = :b"),
            {"c": _now(), "b": batch_id})
    return stats


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--database-url")
    ap.add_argument("--snapshot-dir", default="/tmp/entity-alias-merges")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--rollback", metavar="BATCH_ID")
    args = ap.parse_args(argv)

    engine = _engine(args.database_url)
    if args.rollback:
        print(json.dumps(rollback(engine, args.rollback), ensure_ascii=False, indent=2))
        return 0
    if args.apply:
        print(json.dumps(apply(engine, Path(args.snapshot_dir)), ensure_ascii=False, indent=2))
        return 0
    with engine.connect() as conn:
        pairs = _pairs(conn)
    print(json.dumps({"dry_run": True, "pairs": len(pairs),
                      "sample": pairs[:5]}, ensure_ascii=False, indent=2))
    return 0

if __name__ == "__main__":
    sys.exit(main())
