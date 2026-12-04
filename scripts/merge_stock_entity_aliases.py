"""Reversible merge of stock entity alias twins (``code#<id>`` -> bare ``code``).

An obsolete crawler registered some listed companies twice: a bare code and an
alias ``code#<id>``. Reads union both sides (``fd_open_data_mcp.entities.aliases``);
this script moves the stored rows onto the bare-code entity in reversible batches.

Data-loss guard (rejection 2026-12-04): a row that collides with the bare entity
is only dropped when its value is **identical** (observation value+unit,
identifier string, or embedding). Any collision with a different value is kept
on the alias entity and recorded as ``conflict`` — never deleted. Only aliases
with no remaining observations and no conflicts are marked deprecated.

Every batch:
  1. writes a full JSON snapshot of every affected alias row BEFORE changing
     anything (the backup a rollback restores from);
  2. classifies every alias row into ``moved`` / ``dropped`` (identical dup) /
     ``conflict`` (kept) in ``entity_alias_merge_moves`` and mirrors it into
     ``entity_alias_merge_ledger`` with the original entity id;
  3. never deletes an ``entities`` row.

Re-running ``--apply`` skips already-deprecated aliases, so batches do not
double-process. Shard foreign tables are NOT migrated (known gap): the result
reports ``shard_alias_rows`` and the read union already resolves them.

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

# (table, id column, entity column, conflict-key columns, identical-value predicate)
TABLES = (
    ("semantic_observations", "id", "entity_id",
     ["concept_id", "entity_type", "date", "granularity", "source_used"],
     "COALESCE(t.value,'')=COALESCE(o.value,'') AND COALESCE(t.unit,'')=COALESCE(o.unit,'')"),
    ("entity_source_identifiers", "id", "entity_id", ["entity_type", "source"],
     "t.identifier=o.identifier"),
    ("entity_embeddings", "id", "entity_id", ["model"],
     "t.embedding=o.embedding"),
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
    """CREATE TABLE IF NOT EXISTS entity_alias_merge_moves (
        batch_id VARCHAR(64) NOT NULL,
        table_name VARCHAR(64) NOT NULL,
        row_id BIGINT NOT NULL,
        column_name VARCHAR(32) NOT NULL,
        alias_id BIGINT NOT NULL,
        target_id BIGINT NOT NULL,
        action VARCHAR(16) NOT NULL,
        PRIMARY KEY (batch_id, table_name, row_id, column_name))""",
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


def _deprecated(meta) -> bool:
    if isinstance(meta, str):
        try:
            meta = json.loads(meta) if meta else None
        except ValueError:
            return False
    return bool(meta and meta.get("deprecated"))


def _pairs(conn) -> list[dict]:
    """Alias -> bare-code target for stock twins not yet merged.

    Deprecated aliases are skipped, so a second ``--apply`` only processes the
    remaining debt. Grouping is the same base-code rule as the resolver.
    """
    alias = conn.execute(text(
        "SELECT id, code, metadata_json FROM entities "
        "WHERE entity_type='stock' AND code LIKE '%#%'"
    )).all()
    bare = {r[1]: int(r[0]) for r in conn.execute(text(
        "SELECT id, code FROM entities WHERE entity_type='stock' AND code NOT LIKE '%#%'"
    )).all()}
    out = []
    for eid, code, meta in alias:
        if _deprecated(meta):
            continue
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
    """Full copy of every alias row this batch may touch, written before any write."""
    data: dict = {"pairs": pairs, "rows": {}}
    if pairs:
        ids = "(" + ",".join(str(p["alias_id"]) for p in pairs) + ")"
        data["rows"]["entities"] = _dump(
            conn, f"SELECT id, metadata_json FROM entities WHERE id IN {ids}")
        for table, _id_col, _ecol, _conf, _ident in TABLES:
            data["rows"][table] = _dump(
                conn, f"SELECT * FROM {table} WHERE entity_id IN {ids}")
        data["rows"]["entity_relationships"] = _dump(
            conn, f"SELECT * FROM entity_relationships WHERE source_id IN {ids} "
                  f"OR target_id IN {ids}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, default=str, ensure_ascii=False))


def _classify_moves(conn, batch_id: str, table: str, id_col: str, ecol: str,
                    conflict: list[str], identical: str) -> None:
    """Classify every alias row of one table into moved / dropped / conflict.

    ``moved``    target lacks the key               -> move
    ``dropped``  target has the key with equal value -> safe duplicate, delete
    ``conflict`` target has the key with different value -> KEEP (record only)

    ``row_number`` keeps at most one ``moved`` row per (target,key); any further
    alias row with the same target key is kept as a conflict, so a multi-alias
    target can never violate ``uq_sem_obs``.
    """
    keys = " AND ".join(f"t.{c}=o.{c}" for c in conflict)
    tkey = ", ".join(f"o.{c}" for c in conflict)
    sql = f"""
        WITH cand AS (
            SELECT o.{id_col} AS row_id, o.{ecol} AS alias_id, m.target_id,
                   CASE
                     WHEN NOT EXISTS (SELECT 1 FROM {table} t
                                      WHERE t.entity_id=m.target_id AND {keys})
                       THEN 'moved'
                     WHEN EXISTS (SELECT 1 FROM {table} t
                                  WHERE t.entity_id=m.target_id AND {keys} AND {identical})
                       THEN 'dropped'
                     ELSE 'conflict'
                   END AS action,
                   row_number() OVER (
                     PARTITION BY m.target_id, {tkey} ORDER BY o.{id_col}) AS rn
            FROM {table} o
            JOIN entity_alias_merge_map m
              ON m.alias_id=o.{ecol} AND m.batch_id=:b
        )
        INSERT INTO entity_alias_merge_moves
            (batch_id, table_name, row_id, column_name, alias_id, target_id, action)
        SELECT :b, '{table}', row_id, '{ecol}', alias_id, target_id,
               CASE WHEN action='moved' AND rn>1 THEN 'conflict' ELSE action END
        FROM cand
    """
    conn.execute(text(sql), {"b": batch_id})


def apply(engine: Engine, snapshot_dir: Path) -> dict:
    batch_id = f"alias-merge-{datetime.now(timezone.utc):%Y%m%d%H%M%S}-{uuid4().hex[:8]}"
    snap_path = snapshot_dir / f"{batch_id}.json"
    stats = {"batch_id": batch_id, "pairs": 0, "moved": 0, "dropped": 0,
             "conflict": 0, "shard_gap": None}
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

        for table, id_col, ecol, conflict, identical in TABLES:
            _classify_moves(conn, batch_id, table, id_col, ecol, conflict, identical)
            conn.execute(text(
                "INSERT INTO entity_alias_merge_ledger "
                "(batch_id, table_name, row_id, column_name, from_entity_id, "
                " to_entity_id, action) "
                "SELECT batch_id, table_name, row_id, column_name, alias_id, "
                "       target_id, action FROM entity_alias_merge_moves "
                "WHERE batch_id=:b AND table_name=:t"), {"b": batch_id, "t": table})
            conn.execute(text(
                f"UPDATE {table} SET {ecol}=mv.target_id "
                f"FROM entity_alias_merge_moves mv "
                f"WHERE mv.batch_id=:b AND mv.table_name=:t AND mv.action='moved' "
                f"AND {table}.{id_col}=mv.row_id"), {"b": batch_id, "t": table})
            conn.execute(text(
                f"DELETE FROM {table} WHERE {id_col} IN ("
                f"  SELECT row_id FROM entity_alias_merge_moves "
                f"  WHERE batch_id=:b AND table_name=:t AND action='dropped')"),
                {"b": batch_id, "t": table})

        # Relationships: measured 0 alias edges on 2026-12-04. Refuse to guess if
        # any appear, rather than silently dropping a conflicting edge.
        alias_ids = "(" + ",".join(str(p["alias_id"]) for p in pairs) + ")"
        edges = conn.execute(text(
            f"SELECT count(*) FROM entity_relationships WHERE source_id IN {alias_ids} "
            f"OR target_id IN {alias_ids}")).scalar() or 0
        if edges:
            raise RuntimeError(
                f"{edges} alias relationship rows exist; extend the merge to dedupe "
                "remapped edges before running (refusing to drop data)")
        for col in ("source_id", "target_id"):
            conn.execute(text(
                f"INSERT INTO entity_alias_merge_moves "
                f"(batch_id, table_name, row_id, column_name, alias_id, target_id, action) "
                f"SELECT :b, 'entity_relationships', r.id, '{col}', r.{col}, m.target_id, 'moved' "
                f"FROM entity_relationships r JOIN entity_alias_merge_map m "
                f"ON m.alias_id=r.{col} AND m.batch_id=:b"), {"b": batch_id})
            conn.execute(text(
                f"INSERT INTO entity_alias_merge_ledger "
                f"(batch_id, table_name, row_id, column_name, from_entity_id, "
                f" to_entity_id, action) "
                f"SELECT batch_id, table_name, row_id, column_name, alias_id, target_id, action "
                f"FROM entity_alias_merge_moves WHERE batch_id=:b AND table_name='entity_relationships' "
                f"AND column_name='{col}'"), {"b": batch_id})
            conn.execute(text(
                f"UPDATE entity_relationships SET {col}=mv.target_id "
                f"FROM entity_alias_merge_moves mv "
                f"WHERE mv.batch_id=:b AND mv.table_name='entity_relationships' "
                f"AND mv.column_name='{col}' AND entity_relationships.id=mv.row_id"),
                {"b": batch_id})

        # Deprecate only aliases that no longer hold observations or conflicts.
        if conn.dialect.name == "postgresql":
            conn.execute(text(
                "UPDATE entities e SET metadata_json = "
                "COALESCE(e.metadata_json, '{}'::jsonb) || jsonb_build_object("
                "'deprecated', true, 'merged_into', m.target_id, 'merge_batch_id', :b) "
                "FROM entity_alias_merge_map m "
                "WHERE m.batch_id=:b AND e.id=m.alias_id "
                "AND NOT EXISTS (SELECT 1 FROM semantic_observations o WHERE o.entity_id=m.alias_id) "
                "AND NOT EXISTS (SELECT 1 FROM entity_alias_merge_moves mv "
                "                WHERE mv.batch_id=:b AND mv.alias_id=m.alias_id "
                "                AND mv.action='conflict')"), {"b": batch_id})
        else:
            from fd_open_data_mcp.models import Entity

            ent = Entity.__table__
            for p in pairs:
                left = conn.execute(text(
                    "SELECT count(*) FROM semantic_observations WHERE entity_id=:a"),
                    {"a": p["alias_id"]}).scalar() or 0
                conflicts = conn.execute(text(
                    "SELECT count(*) FROM entity_alias_merge_moves "
                    "WHERE batch_id=:b AND alias_id=:a AND action='conflict'"),
                    {"b": batch_id, "a": p["alias_id"]}).scalar() or 0
                if left or conflicts:
                    continue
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

        # Known gap: shard foreign tables are read-union'd but not migrated here.
        # Counting them means scanning FDW row sets (minutes); record the names
        # only and let the criterion report the gap.
        if conn.dialect.name == "postgresql":
            try:
                stats["shard_gap"] = [r[0] for r in conn.execute(text(
                    "SELECT c.relname FROM pg_class c JOIN pg_foreign_table ft "
                    "ON ft.ftrelid=c.oid WHERE c.relname LIKE 'ft_sem_obs_%'")).all()]
            except Exception:  # noqa: BLE001 - catalog visibility is best-effort
                stats["shard_gap"] = "unavailable"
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

        moved = conn.execute(text(
            "SELECT DISTINCT table_name, column_name FROM entity_alias_merge_ledger "
            "WHERE batch_id=:b AND action='moved'"), {"b": batch_id}).all()
        for table, column in moved:
            result = conn.execute(text(
                f"UPDATE {table} SET {column}=l.from_entity_id "
                f"FROM entity_alias_merge_ledger l "
                f"WHERE l.batch_id=:b AND l.table_name='{table}' "
                f"AND l.column_name='{column}' AND l.action='moved' "
                f"AND {table}.id=l.row_id"), {"b": batch_id})
            stats["restored"] += result.rowcount or 0

        dropped: dict[str, set[int]] = {}
        for table, row_id in conn.execute(text(
                "SELECT table_name, row_id FROM entity_alias_merge_ledger "
                "WHERE batch_id=:b AND action='dropped'"), {"b": batch_id}).all():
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

        # Restore alias metadata only for entities this batch touched.
        from fd_open_data_mcp.models import Entity

        ent = Entity.__table__
        touched = {int(r[0]) for r in conn.execute(text(
            "SELECT DISTINCT alias_id FROM entity_alias_merge_map WHERE batch_id=:b"),
            {"b": batch_id}).all()}
        entity_rows = [(r["id"], r.get("metadata_json"))
                       for r in snap.get("rows", {}).get("entities", [])
                       if int(r["id"]) in touched]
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
