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

Conflict policy is insert-only: when the bare entity already holds the same
(point, source), the target row wins and the alias duplicate is dropped (the
snapshot keeps it for rollback).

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

# (table, id column, entity column, conflict-key columns)
TABLES = (
    ("semantic_observations", "id", "entity_id",
     ["concept_id", "entity_type", "date", "granularity", "source_used"]),
    ("entity_source_identifiers", "id", "entity_id", ["entity_type", "source"]),
    ("entity_embeddings", "id", "entity_id", ["model"]),
)

DDL = (
    """CREATE TABLE IF NOT EXISTS entity_alias_merge_batches (
        batch_id VARCHAR(64) PRIMARY KEY,
        snapshot_path VARCHAR(512),
        created_at TIMESTAMP,
        rolled_back_at TIMESTAMP)""",
    """CREATE TABLE IF NOT EXISTS entity_alias_merge_map (
        batch_id VARCHAR(64) NOT NULL,
        alias_id BIGINT NOT NULL,
        target_id BIGINT NOT NULL,
        PRIMARY KEY (batch_id, alias_id))""",
    """CREATE TABLE IF NOT EXISTS entity_alias_merge_ledger (
        batch_id VARCHAR(64) NOT NULL,
        table_name VARCHAR(64) NOT NULL,
        row_id BIGINT NOT NULL,
        column_name VARCHAR(32) NOT NULL,
        from_entity_id BIGINT NOT NULL,
        to_entity_id BIGINT NOT NULL,
        action VARCHAR(16) NOT NULL,
        PRIMARY KEY (batch_id, table_name, row_id, column_name))""",
)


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
    alias = conn.execute(text(
        "SELECT id, code FROM entities WHERE entity_type = 'stock' AND code LIKE '%#%'"
    )).all()
    bare = {r[1]: int(r[0]) for r in conn.execute(text(
        "SELECT id, code FROM entities WHERE entity_type = 'stock' AND code NOT LIKE '%#%'"
    )).all()}
    out = []
    for eid, code in alias:
        base = str(code).split("#", 1)[0]
        if base in bare:
            out.append({"alias_id": int(eid), "target_id": bare[base]})
    return sorted(out, key=lambda p: p["alias_id"])


def _ensure(conn) -> None:
    for ddl in DDL:
        conn.execute(text(ddl))


def _dump(conn, sql: str) -> list[dict]:
    return [dict(r._mapping) for r in conn.execute(text(sql)).all()]


def _snapshot(conn, pairs: list[dict], path: Path) -> None:
    """Full copy of every row this batch will touch, written before any write."""
    alias_ids = [p["alias_id"] for p in pairs]
    data: dict = {"pairs": pairs, "rows": {}}
    if not alias_ids:
        data["rows"] = {}
    else:
        ids = "(" + ",".join(str(int(i)) for i in alias_ids) + ")"
        data["rows"]["entities"] = _dump(
            conn, f"SELECT id, metadata_json FROM entities WHERE id IN {ids}")
        for table, _id_col, _ecol, _conf in TABLES:
            data["rows"][table] = _dump(
                conn, f"SELECT * FROM {table} WHERE entity_id IN {ids}")
        data["rows"]["entity_relationships"] = _dump(
            conn, f"SELECT * FROM entity_relationships WHERE source_id IN {ids} "
                  f"OR target_id IN {ids}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, default=str, ensure_ascii=False))


def _conflict(alias: str, conflict_cols: list[str]) -> str:
    """SQL predicate: the bare entity already holds the same point/source."""
    return ("EXISTS (SELECT 1 FROM {tbl} t WHERE t.entity_id=m.target_id"
            + "".join(f" AND t.{c}={alias}.{c}" for c in conflict_cols) + ")")


def apply(engine: Engine, snapshot_dir: Path) -> dict:
    batch_id = f"alias-merge-{datetime.now(timezone.utc):%Y%m%d%H%M%S}-{uuid4().hex[:8]}"
    snap_path = snapshot_dir / f"{batch_id}.json"
    stats = {"batch_id": batch_id, "pairs": 0, "moved": 0, "dropped": 0}
    with engine.begin() as conn:
        _ensure(conn)
        pairs = _pairs(conn)
        stats["pairs"] = len(pairs)
        if not pairs:
            return stats
        _snapshot(conn, pairs, snap_path)
        conn.execute(text(
            "INSERT INTO entity_alias_merge_batches (batch_id, snapshot_path, created_at) "
            "VALUES (:b, :p, :c)"), {"b": batch_id, "p": str(snap_path), "c": _now()})
        values = ",".join(f"('{batch_id}',{p['alias_id']},{p['target_id']})" for p in pairs)
        conn.execute(text(
            "INSERT INTO entity_alias_merge_map (batch_id, alias_id, target_id) "
            f"VALUES {values}"))

        def ledger(table, id_col, ecol, conflict, action, exists: bool):
            cond = _conflict("o", conflict).format(tbl=table)
            if not exists:
                cond = "NOT " + cond
            sql = (f"INSERT INTO entity_alias_merge_ledger "
                   f"(batch_id, table_name, row_id, column_name, from_entity_id, "
                   f"to_entity_id, action) "
                   f"SELECT :b, '{table}', o.{id_col}, '{ecol}', o.{ecol}, m.target_id, '{action}' "
                   f"FROM {table} o JOIN entity_alias_merge_map m "
                   f"ON m.alias_id=o.{ecol} AND m.batch_id=:b WHERE {cond}")
            conn.execute(text(sql), {"b": batch_id})

        for table, id_col, ecol, conflict in TABLES:
            cond = _conflict("o", conflict).format(tbl=table)
            cond_u = _conflict(table, conflict).format(tbl=table)
            # 1. record + move the points the bare entity does not already hold
            ledger(table, id_col, ecol, conflict, "moved", exists=False)
            conn.execute(text(
                f"UPDATE {table} SET {ecol}=m.target_id "
                f"FROM entity_alias_merge_map m "
                f"WHERE m.batch_id=:b AND {table}.{ecol}=m.alias_id AND NOT {cond_u}"),
                {"b": batch_id})
            # 2. record + drop the duplicates the bare entity already holds
            ledger(table, id_col, ecol, conflict, "dropped", exists=True)
            conn.execute(text(
                f"DELETE FROM {table} WHERE {id_col} IN ("
                f"  SELECT o.{id_col} FROM {table} o JOIN entity_alias_merge_map m "
                f"  ON m.alias_id=o.{ecol} AND m.batch_id=:b WHERE {cond})"),
                {"b": batch_id})

        # Relationships: remap either side; measured 0 alias edges on 2026-12-04.
        # shortcut: no conflict dedup for edges, upgrade if alias edges appear.
        for col in ("source_id", "target_id"):
            conn.execute(text(
                f"INSERT INTO entity_alias_merge_ledger "
                f"(batch_id, table_name, row_id, column_name, from_entity_id, "
                f"to_entity_id, action) "
                f"SELECT :b, 'entity_relationships', r.id, '{col}', r.{col}, m.target_id, 'moved' "
                f"FROM entity_relationships r JOIN entity_alias_merge_map m "
                f"ON m.alias_id=r.{col} AND m.batch_id=:b"), {"b": batch_id})
            conn.execute(text(
                f"UPDATE entity_relationships SET {col}=m.target_id "
                f"FROM entity_alias_merge_map m "
                f"WHERE m.batch_id=:b AND entity_relationships.{col}=m.alias_id"),
                {"b": batch_id})

        # Deprecate the alias entity (never delete the row).
        if conn.dialect.name == "postgresql":
            conn.execute(text(
                "UPDATE entities e SET metadata_json = "
                "COALESCE(e.metadata_json, '{}'::jsonb) || jsonb_build_object("
                "'deprecated', true, 'merged_into', m.target_id, 'merge_batch_id', :b) "
                "FROM entity_alias_merge_map m "
                "WHERE m.batch_id=:b AND e.id=m.alias_id"), {"b": batch_id})
        else:
            from fd_open_data_mcp.models import Entity

            ent = Entity.__table__
            for p in pairs:
                row = conn.execute(ent.select().where(ent.c.id == p["alias_id"])).first()
                meta = dict(row.metadata_json or {}) if row is not None else {}
                meta.update({"deprecated": True, "merged_into": p["target_id"],
                             "merge_batch_id": batch_id})
                conn.execute(ent.update().where(ent.c.id == p["alias_id"])
                             .values(metadata_json=meta))

        counts = conn.execute(text(
            "SELECT action, count(*) FROM entity_alias_merge_ledger "
            "WHERE batch_id=:b GROUP BY action"), {"b": batch_id}).all()
        for action, n in counts:
            stats[action] = int(n)
    return stats


def rollback(engine: Engine, batch_id: str) -> dict:
    stats = {"batch_id": batch_id, "restored": 0, "reinserted": 0}
    with engine.begin() as conn:
        _ensure(conn)
        batch = conn.execute(text(
            "SELECT snapshot_path FROM entity_alias_merge_batches WHERE batch_id = :b"),
            {"b": batch_id}).first()
        if batch is None:
            raise SystemExit(f"unknown batch {batch_id}")
        snap = json.loads(Path(batch[0]).read_text())

        # 1. Move every 'moved' row back to its original entity, set-based.
        moved = conn.execute(text(
            "SELECT DISTINCT table_name, column_name FROM entity_alias_merge_ledger "
            "WHERE batch_id=:b AND action='moved'"), {"b": batch_id}).all()
        for table, column in moved:
            conn.execute(text(
                f"UPDATE {table} SET {column}=l.from_entity_id "
                f"FROM entity_alias_merge_ledger l "
                f"WHERE l.batch_id=:b AND l.table_name='{table}' "
                f"AND l.column_name='{column}' AND l.action='moved' "
                f"AND {table}.id=l.row_id"), {"b": batch_id})
            stats["restored"] += conn.execute(text(
                "SELECT count(*) FROM entity_alias_merge_ledger "
                "WHERE batch_id=:b AND table_name=:t AND action='moved'"),
                {"b": batch_id, "t": table}).scalar() or 0

        # 2. Re-insert every 'dropped' row from the snapshot.
        dropped: dict[str, set[int]] = {}
        for table, row_id, _c, _f, action in conn.execute(text(
                "SELECT table_name, row_id, column_name, from_entity_id, action "
                "FROM entity_alias_merge_ledger WHERE batch_id=:b AND action='dropped'"),
                {"b": batch_id}).all():
            dropped.setdefault(table, set()).add(int(row_id))
        is_pg = conn.dialect.name == "postgresql"
        raw = conn.connection
        for table, rows in snap.get("rows", {}).items():
            if table == "entities":
                continue
            wanted = dropped.get(table, set())
            batch = [r for r in rows if int(r["id"]) in wanted]
            if not batch:
                continue
            cols = ", ".join(batch[0])
            if is_pg:
                from psycopg2.extras import execute_values

                cur = raw.cursor()
                try:
                    execute_values(
                        cur,
                        f"INSERT INTO {table} ({cols}) VALUES %s ON CONFLICT DO NOTHING",
                        [tuple(r.values()) for r in batch])
                finally:
                    cur.close()
            else:
                n = len(batch[0])
                vals = ", ".join(f":v{i}" for i in range(n))
                conn.execute(text(
                    f"INSERT INTO {table} ({cols}) VALUES ({vals}) ON CONFLICT DO NOTHING"),
                    [{f"v{i}": v for i, v in enumerate(r.values())} for r in batch])
            stats["reinserted"] += len(batch)

        # 3. Restore the alias entity metadata from the snapshot.
        from fd_open_data_mcp.models import Entity

        ent = Entity.__table__
        entity_rows = [(r["id"], r.get("metadata_json"))
                       for r in snap.get("rows", {}).get("entities", [])]
        if entity_rows and is_pg:
            from psycopg2.extras import Json

            def _meta(m):
                if isinstance(m, str):
                    m = json.loads(m) if m else None
                return Json(m) if m is not None else None

            cur = raw.cursor()
            try:
                cur.executemany("UPDATE entities SET metadata_json=%s WHERE id=%s",
                                [(_meta(m), i) for i, m in entity_rows])
            finally:
                cur.close()
        else:
            for i, m in entity_rows:
                if isinstance(m, str):
                    m = json.loads(m) if m else None
                conn.execute(ent.update().where(ent.c.id == i).values(metadata_json=m))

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
