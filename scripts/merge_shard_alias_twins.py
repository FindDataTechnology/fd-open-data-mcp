"""Reversible in-place migration of stock alias twins on a shard database.

`merge_stock_entity_aliases.py` migrated the canonical (master) table. The
shards (`guangzhou-xinru2/3`) still hold rows keyed by alias entities
(``code#<id>``), so the alias-twin reader reports them as ``shard_ok=false``.
This script migrates those rows where they live, in reversible batches.

Collision strategy (same taxonomy as the base migration, but the shard has no
``uq_sem_obs`` unique key, so differing values can travel with the row):

  moved     no row on the bare-code target for this natural key -> UPDATE
  dropped   a target row exists with the *same* value+unit       -> DELETE
  conflict  a target row exists with a *different* value         -> UPDATE
            (the value is preserved on the target; nothing is lost)

Only ``dropped`` rows are removed, and every dropped row is copied in full to
``shard_alias_merge_snapshot`` in the same transaction *before* the DELETE.
``moved``/``conflict`` rows change only ``entity_id``; the ledger stores
``(row_id, alias_id, target_id)``, which is enough to put them back exactly.

Batching keeps transactions small (10M rows on xinru2). Each batch:
  1. classifies case alias rows into a temp table,
  2. snapshots the rows it will delete,
  3. records the ledger,
  4. applies UPDATE/DELETE,
  5. asserts no alias rows remain for that batch.

Rollback restores the UPDATEs from the ledger and reinserts the snapshotted
rows; rerunning it for an already-rolled-back batch is refused.

xinru3 is a compressed hypertable. A joined UPDATE/DELETE cannot prune
compressed batches (the join predicate is not a scan key) and decompresses
whole chunks; measured 2026-12-04 it filled xinru3's 1.5G free disk. Use
``--rowwise`` there: it groups by alias so ``entity_id`` (the compression
orderby) is a scan key and only the affected batches decompress.

Usage:
    python scripts/merge_shard_alias_twins.py --master-url M --shard-url S --dry-run
    python scripts/merge_shard_alias_twins.py --master-url M --shard-url S \
        --apply --batch-aliases 25 [--limit 50] [--rowwise]
    python scripts/merge_shard_alias_twins.py --master-url M --shard-url S \
        --rollback <batch_id> [--rowwise]
    python scripts/merge_shard_alias_twins.py --master-url M --shard-url S \
        --verify <batch_id>

The master URL is read from ``FD_OPEN_DATA_MCP_DATABASE_URL`` when omitted.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

OBS = "semantic_observations"
KEY_COLS = ("concept_id", "entity_type", "date", "granularity", "source_used")

DDL = (
    """CREATE TABLE IF NOT EXISTS shard_alias_merge_batches (
        batch_id VARCHAR(80) PRIMARY KEY,
        shard VARCHAR(128),
        created_at TIMESTAMP,
        rolled_back_at TIMESTAMP,
        stats JSON)""",
    """CREATE TABLE IF NOT EXISTS shard_alias_merge_map (
        batch_id VARCHAR(80) NOT NULL,
        alias_id BIGINT NOT NULL,
        target_id BIGINT NOT NULL,
        PRIMARY KEY (batch_id, alias_id))""",
    """CREATE TABLE IF NOT EXISTS shard_alias_merge_ledger (
        batch_id VARCHAR(80) NOT NULL,
        row_id BIGINT NOT NULL,
        alias_id BIGINT NOT NULL,
        target_id BIGINT NOT NULL,
        action VARCHAR(16) NOT NULL,
        PRIMARY KEY (batch_id, row_id))""",
    """CREATE TABLE IF NOT EXISTS shard_alias_merge_snapshot (
        batch_id VARCHAR(80) NOT NULL,
        row_id BIGINT NOT NULL,
        concept_id INTEGER,
        entity_type VARCHAR(32),
        entity_id INTEGER,
        date VARCHAR(64),
        date_ts DATE,
        granularity VARCHAR(8),
        value VARCHAR(255),
        unit VARCHAR(64),
        source_used VARCHAR(64),
        fetched_at TIMESTAMP,
        PRIMARY KEY (batch_id, row_id))""",
)


def _engine(url: str | None, env: str) -> Engine:
    url = url or os.environ.get(env)
    if not url:
        raise SystemExit(f"set {env} or pass {'--master-url' if env == 'FD_OPEN_DATA_MCP_DATABASE_URL' else '--shard-url'}")
    return create_engine(url)


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _ensure(conn) -> None:
    for ddl in DDL:
        conn.execute(text(ddl))


def _pairs(conn) -> list[dict]:
    """All stock alias -> bare-code targets (deprecated included: shard rows remain)."""
    bare = {r[1]: int(r[0]) for r in conn.execute(text(
        "SELECT id, code FROM entities WHERE entity_type='stock' "
        "AND code NOT LIKE '%#%'")).all()}
    out = []
    for eid, code in conn.execute(text(
            "SELECT id, code FROM entities WHERE entity_type='stock' "
            "AND code LIKE '%#%'")).all():
        base = str(code).split("#", 1)[0]
        if base in bare:
            out.append({"alias_id": int(eid), "target_id": bare[base]})
    return sorted(out, key=lambda p: p["alias_id"])


def _values(pairs: list[dict]) -> str:
    return ",".join(f"({p['alias_id']},{p['target_id']})" for p in pairs)


def _classify(conn, pairs: list[dict]) -> None:
    """Materialize per-row actions for this batch into temp table ``cls``.

    A per-row correlated EXISTS probes every hypertable chunk (~139 index
    scans each) because chunk exclusion cannot prune on an outer-row value:
    measured 42s for 31k rows. Scanning the batch's target entities once and
    hash-joining on the natural key cuts that to one scan per side.
    """
    conn.execute(text("DROP TABLE IF EXISTS cls"))
    conn.execute(text(
        "CREATE TEMP TABLE cls AS "
        "WITH amap(alias_id,target_id) AS (VALUES " + _values(pairs) + "), "
        "a AS (SELECT o.id AS row_id, o.entity_id AS alias_id, m.target_id, "
        "  o.concept_id, o.entity_type, o.date, o.granularity, o.source_used, "
        "  o.date_ts, COALESCE(o.value,'') AS v, COALESCE(o.unit,'') AS u "
        "  FROM " + OBS + " o JOIN amap m ON m.alias_id=o.entity_id "
        "  WHERE o.entity_type='stock'), "
        "tt AS (SELECT t.entity_id, t.concept_id, t.entity_type, t.date, "
        "  t.granularity, t.source_used, t.date_ts, "
        "  COALESCE(t.value,'') AS v, COALESCE(t.unit,'') AS u "
        "  FROM " + OBS + " t WHERE t.entity_type='stock' "
        "  AND t.entity_id IN (SELECT target_id FROM amap)) "
        "SELECT a.row_id, a.alias_id, a.target_id, "
        "  CASE WHEN count(tt.entity_id)=0 THEN 'moved' "
        "       WHEN bool_or(tt.v=a.v AND tt.u=a.u) THEN 'dropped' "
        "       ELSE 'conflict' END AS action "
        "FROM a LEFT JOIN tt ON tt.entity_id=a.target_id "
        "  AND tt.concept_id=a.concept_id AND tt.entity_type=a.entity_type "
        "  AND tt.date=a.date AND tt.granularity=a.granularity "
        "  AND tt.source_used=a.source_used AND tt.date_ts=a.date_ts "
        "GROUP BY a.row_id, a.alias_id, a.target_id, a.v, a.u"))
    conn.execute(text("CREATE INDEX ON cls (row_id)"))
    conn.execute(text("CREATE INDEX ON cls (action)"))


def _counts(conn) -> dict:
    return {a: int(n) for a, n in conn.execute(text(
        "SELECT action, count(*) FROM cls GROUP BY action")).all()}


def _prepare(conn, shard: str) -> None:
    _ensure(conn)
    conn.execute(text("SET LOCAL statement_timeout = '900000'"))
    # xinru3 is compressed; bounded per-batch decompression, not per-chunk.
    try:
        conn.execute(text("SET LOCAL timescaledb.enable_dml_decompression = true"))
    except Exception:  # noqa: BLE001 - not a timescale shard
        pass


def apply_batch(engine: Engine, shard: str, pairs: list[dict],
                rowwise: bool = False) -> dict:
    batch_id = f"shard-alias-{shard}-{datetime.now(timezone.utc):%Y%m%d%H%M%S}-{uuid4().hex[:8]}"
    stats = {"batch_id": batch_id, "shard": shard, "pairs": len(pairs),
             "rows": 0, "moved": 0, "dropped": 0, "conflict": 0,
             "remaining_alias_rows": None}
    with engine.begin() as conn:
        _prepare(conn, shard)
        _classify(conn, pairs)
        counts = _counts(conn)
        stats.update(counts)
        stats["rows"] = sum(counts.values())
        if not stats["rows"]:
            stats["skipped"] = "no alias rows left"
            return stats
        conn.execute(text(
            "INSERT INTO shard_alias_merge_batches (batch_id, shard, created_at, stats) "
            "VALUES (:b, :s, :c, :j)"),
            {"b": batch_id, "s": shard, "c": _now(), "j": json.dumps(stats)})
        conn.execute(text(
            "INSERT INTO shard_alias_merge_map (batch_id, alias_id, target_id) VALUES "
            + ",".join(f"('{batch_id}',{p['alias_id']},{p['target_id']})" for p in pairs)))
        # Snapshot BEFORE deleting: full row of every 'dropped' candidate.
        conn.execute(text(
            "INSERT INTO shard_alias_merge_snapshot "
            "(batch_id,row_id,concept_id,entity_type,entity_id,date,date_ts,"
            " granularity,value,unit,source_used,fetched_at) "
            "SELECT :b,o.id,o.concept_id,o.entity_type,o.entity_id,o.date,o.date_ts,"
            "       o.granularity,o.value,o.unit,o.source_used,o.fetched_at "
            "FROM " + OBS + " o JOIN cls c ON c.row_id=o.id "
            "WHERE c.action='dropped'"), {"b": batch_id})
        conn.execute(text(
            "INSERT INTO shard_alias_merge_ledger "
            "(batch_id,row_id,alias_id,target_id,action) "
            "SELECT :b,row_id,alias_id,target_id,action FROM cls"), {"b": batch_id})
        if rowwise:
            # Compressed chunks: a joined UPDATE cannot prune batches (the join
            # predicate is not a scan key) and decompresses the whole chunk —
            # measured: filled xinru3's 1.5G free disk. Group by alias so the
            # `entity_id` scan key (the compression orderby) prunes batches.
            groups = conn.execute(text(
                "SELECT alias_id, target_id, action, array_agg(row_id) "
                "FROM cls GROUP BY alias_id, target_id, action")).all()
            for alias_id, target_id, action, row_ids in groups:
                ids = ",".join(str(int(r)) for r in row_ids)
                if action == "dropped":
                    conn.execute(text(
                        f"DELETE FROM {OBS} WHERE entity_id=:a AND id IN ({ids})"),
                        {"a": int(alias_id)})
                else:
                    conn.execute(text(
                        f"UPDATE {OBS} SET entity_id=:t WHERE entity_id=:a AND id IN ({ids})"),
                        {"t": int(target_id), "a": int(alias_id)})
        else:
            conn.execute(text(
                "UPDATE " + OBS + " o SET entity_id=c.target_id FROM cls c "
                "WHERE c.row_id=o.id AND c.action IN ('moved','conflict')"))
            conn.execute(text(
                "DELETE FROM " + OBS + " o USING cls c "
                "WHERE c.row_id=o.id AND c.action='dropped'"))
        ids = "(" + ",".join(str(p["alias_id"]) for p in pairs) + ")"
        left = conn.execute(text(
            f"SELECT count(*) FROM {OBS} WHERE entity_type='stock' "
            f"AND entity_id IN {ids}")).scalar() or 0
        stats["remaining_alias_rows"] = int(left)
        if left:
            raise RuntimeError(f"{left} alias rows remain after batch {batch_id}")
        conn.execute(text("UPDATE shard_alias_merge_batches SET stats=:j WHERE batch_id=:b"),
                     {"j": json.dumps(stats), "b": batch_id})
    return stats


def rollback(engine: Engine, batch_id: str, rowwise: bool = False) -> dict:
    stats = {"batch_id": batch_id, "restored": 0, "reinserted": 0}
    with engine.begin() as conn:
        _ensure(conn)
        row = conn.execute(text(
            "SELECT rolled_back_at FROM shard_alias_merge_batches WHERE batch_id=:b"),
            {"b": batch_id}).first()
        if row is None:
            raise SystemExit(f"unknown batch {batch_id}")
        if row[0] is not None:
            raise SystemExit(f"batch {batch_id} already rolled back at {row[0]}")
        _prepare(conn, "rollback")
        if rowwise:
            # Same compressed-chunk constraint as apply: a join on row_id cannot
            # prune batches and decompresses every chunk (measured: 2.8G bloat).
            # Group by alias so the target `entity_id` is a scan key.
            moved = conn.execute(text(
                "SELECT alias_id, target_id, array_agg(row_id) "
                "FROM shard_alias_merge_ledger WHERE batch_id=:b "
                "AND action IN ('moved','conflict') "
                "GROUP BY alias_id, target_id"), {"b": batch_id}).all()
            for alias_id, target_id, row_ids in moved:
                ids = ",".join(str(int(r)) for r in row_ids)
                stats["restored"] += conn.execute(text(
                    f"UPDATE {OBS} SET entity_id=:a "
                    f"WHERE entity_id=:t AND id IN ({ids})"),
                    {"a": int(alias_id), "t": int(target_id)}).rowcount or 0
        else:
            stats["restored"] = conn.execute(text(
                "UPDATE " + OBS + " o SET entity_id=l.alias_id "
                "FROM shard_alias_merge_ledger l "
                "WHERE l.batch_id=:b AND l.action IN ('moved','conflict') "
                "AND o.id=l.row_id"), {"b": batch_id}).rowcount or 0
        stats["reinserted"] = conn.execute(text(
            "INSERT INTO " + OBS + " "
            "(id,concept_id,entity_type,entity_id,date,date_ts,granularity,"
            " value,unit,source_used,fetched_at) OVERRIDING SYSTEM VALUE "
            "SELECT row_id,concept_id,entity_type,entity_id,date,date_ts,granularity,"
            "       value,unit,source_used,fetched_at "
            "FROM shard_alias_merge_snapshot WHERE batch_id=:b"), {"b": batch_id}).rowcount or 0
        conn.execute(text(
            "UPDATE shard_alias_merge_batches SET rolled_back_at=:c WHERE batch_id=:b"),
            {"c": _now(), "b": batch_id})
        # Post-rollback the alias rows are back; verify() would rightly report
        # them as "not on target", so check the restore itself instead.
        alias_ids = conn.execute(text(
            "SELECT alias_id FROM shard_alias_merge_map WHERE batch_id=:b"),
            {"b": batch_id}).all()
        ids = "(" + ",".join(str(int(r[0])) for r in alias_ids) + ")"
        stats["alias_rows_after"] = int(conn.execute(text(
            f"SELECT count(*) FROM {OBS} WHERE entity_type='stock' "
            f"AND entity_id IN {ids}")).scalar() or 0)
        stats["expected_alias_rows"] = int(conn.execute(text(
            "SELECT count(*) FROM shard_alias_merge_ledger WHERE batch_id=:b "
            "AND action IN ('moved','conflict')"), {"b": batch_id}).scalar() or 0)
    return stats


def verify(conn, batch_id: str) -> dict:
    """Prove each ledgered row is where it should be and alias rows are gone."""
    bad_move = conn.execute(text(
        "SELECT count(*) FROM shard_alias_merge_ledger l JOIN " + OBS + " o ON o.id=l.row_id "
        "WHERE l.batch_id=:b AND l.action IN ('moved','conflict') "
        "AND o.entity_id <> l.target_id"), {"b": batch_id}).scalar() or 0
    snap = conn.execute(text(
        "SELECT count(*) FROM shard_alias_merge_snapshot WHERE batch_id=:b"),
        {"b": batch_id}).scalar() or 0
    # Every snapshotted (deleted) row must still have an equal row on the target.
    snap_missing = conn.execute(text(
        "SELECT count(*) FROM shard_alias_merge_snapshot s WHERE s.batch_id=:b "
        "AND NOT EXISTS (SELECT 1 FROM " + OBS + " t WHERE t.entity_id IN "
        "  (SELECT target_id FROM shard_alias_merge_map m WHERE m.batch_id=:b "
        "   AND m.alias_id=s.entity_id) "
        "  AND t.concept_id=s.concept_id AND t.entity_type=s.entity_type "
        "  AND t.date=s.date AND t.granularity=s.granularity "
        "  AND t.source_used=s.source_used "
        "  AND COALESCE(t.value,'')=COALESCE(s.value,'') "
        "  AND COALESCE(t.unit,'')=COALESCE(s.unit,''))"), {"b": batch_id}).scalar() or 0
    alias_ids = conn.execute(text(
        "SELECT alias_id FROM shard_alias_merge_map WHERE batch_id=:b"), {"b": batch_id}).all()
    left = 0
    if alias_ids:
        ids = "(" + ",".join(str(int(r[0])) for r in alias_ids) + ")"
        left = conn.execute(text(
            f"SELECT count(*) FROM {OBS} WHERE entity_type='stock' "
            f"AND entity_id IN {ids}")).scalar() or 0
    return {"bad_moves": int(bad_move), "snapshot_rows": int(snap),
            "snapshot_missing_target": int(snap_missing),
            "remaining_alias_rows": int(left)}


def _batches(pairs: list[dict], n: int) -> list[list[dict]]:
    return [pairs[i:i + n] for i in range(0, len(pairs), n)]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--master-url")
    ap.add_argument("--shard-url")
    ap.add_argument("--shard-name", default="shard")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--rollback", metavar="BATCH_ID")
    ap.add_argument("--verify", metavar="BATCH_ID")
    ap.add_argument("--batch-aliases", type=int, default=25)
    ap.add_argument("--limit", type=int, help="cap aliases processed (drill)")
    ap.add_argument("--only-alias", help="comma-separated alias ids to process (drill)")
    ap.add_argument("--rowwise", action="store_true",
                    help="per-alias DML: required on compressed shards (xinru3)")
    args = ap.parse_args(argv)

    shard = _engine(args.shard_url, "FD_SHARD_DATABASE_URL")
    if args.rollback:
        print(json.dumps(rollback(shard, args.rollback, rowwise=args.rowwise),
                         ensure_ascii=False, indent=2))
        return 0
    if args.verify:
        with shard.connect() as conn:
            print(json.dumps(verify(conn, args.verify), ensure_ascii=False, indent=2))
        return 0
    master = _engine(args.master_url, "FD_OPEN_DATA_MCP_DATABASE_URL")
    with master.connect() as conn:
        pairs = _pairs(conn)
    if args.limit:
        pairs = pairs[:args.limit]
    if args.only_alias:
        keep = {int(x) for x in args.only_alias.split(",") if x.strip()}
        pairs = [p for p in pairs if p["alias_id"] in keep]
    groups = _batches(pairs, args.batch_aliases)

    if args.apply:
        out = {"shard": args.shard_name, "aliases": len(pairs), "batches": []}
        for i, g in enumerate(groups, 1):
            st = apply_batch(shard, args.shard_name, g, rowwise=args.rowwise)
            out["batches"].append(st)
            print(f"[{i}/{len(groups)}] {st.get('batch_id')} rows={st.get('rows')} "
                  f"moved={st.get('moved')} dropped={st.get('dropped')} "
                  f"conflict={st.get('conflict')} left={st.get('remaining_alias_rows')}",
                  file=sys.stderr, flush=True)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    # dry-run: classify only, no writes
    total = {"moved": 0, "dropped": 0, "conflict": 0, "rows": 0}
    per_batch = []
    with shard.connect() as conn:
        for g in groups:
            conn.execute(text("SET statement_timeout = '900000'"))
            _classify(conn, g)
            c = _counts(conn)
            c["rows"] = sum(c.values())
            for k in ("moved", "dropped", "conflict", "rows"):
                total[k] += c.get(k, 0)
            per_batch.append({"aliases": len(g), **c})
            conn.rollback()
    print(json.dumps({"dry_run": True, "aliases": len(pairs), "total": total,
                      "batches": per_batch}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
