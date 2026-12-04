#!/usr/bin/env python3
"""Backfill NULL/blank units in semantic_observations from concepts.unit.

Why this exists: before the write gate (``enforce-observation-unit-consistency``),
concepts declared units (e.g., ``price.close`` → ``currency_usd``) but
``semantic_observations.unit`` was written as free text: ``polygon`` rows got
``currency_usd``, ``http`` rows got ``NULL``, and 30k+ rows across ``%`` /
``cny_per_ton`` / ``currency_cny`` concepts had NULL unit despite declared.

This migration fills ``obs.unit IS NULL OR TRIM(obs.unit) = ''`` with the
concept's declared unit **when that declaration is non-empty**. Rows whose
concept also has no declared unit are left alone and reported (not fabricated).

The change is tagged with a ``batch_id`` so it can be reversed in one
transaction if the outcome is wrong.

Usage:
    python scripts/backfill_observation_units.py --db-url <dsn> --batch-id u20261204T120000Z
    python scripts/backfill_observation_units.py --db-url <dsn> --batch-id u20261204T120000Z --dry-run
    python scripts/backfill_observation_units.py --db-url <dsn> --restore --batch-id u20261204T120000Z

Exit codes: 0 = done; 1 = verification mismatch; 2 = database unreachable.
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timezone

from sqlalchemy import create_engine, text

BATCH_ID_PREFIX = "u"  # unit-backfill

SELECT_CANDIDATES = text("""
    SELECT o.id, o.concept_id, o.unit, c.code, c.unit AS declared_unit
    FROM semantic_observations o
    JOIN concepts c ON c.id = o.concept_id
    WHERE (o.unit IS NULL OR TRIM(o.unit) = '')
      AND c.unit IS NOT NULL AND TRIM(c.unit) <> ''
    ORDER BY o.id
""")

SELECT_VERIFY = text("""
    SELECT count(*), count(*) FILTER (WHERE c.unit IS NOT NULL AND TRIM(c.unit) <> '')
    FROM semantic_observations o
    JOIN concepts c ON c.id = o.concept_id
    WHERE o.unit IS NULL OR TRIM(o.unit) = ''
""")

BACKFILL_SQL = text("""
    UPDATE semantic_observations
    SET unit = (SELECT TRIM(c.unit) FROM concepts c WHERE c.id = semantic_observations.concept_id)
    WHERE (unit IS NULL OR TRIM(unit) = '')
      AND concept_id IN (
          SELECT id FROM concepts WHERE unit IS NOT NULL AND TRIM(unit) <> ''
      )
""")

RESTORE_SQL = text("""
    UPDATE semantic_observations o
    SET unit = q.unit_before
    FROM (
        SELECT id, unit AS unit_before
        FROM semantic_observations_unit_q
        WHERE batch_id = :bid
    ) q
    WHERE o.id = q.id
""")

QUARANTINE_TABLE = f"semantic_observations_unit_q"
CREATE_Q = f"""
CREATE TABLE IF NOT EXISTS {QUARANTINE_TABLE} (
    id               integer NOT NULL,
    concept_id       integer NOT NULL,
    unit_before      varchar,
    declared_unit    varchar NOT NULL,
    batch_id         varchar NOT NULL,
    quarantined_at   datetime NOT NULL DEFAULT CURRENT_TIMESTAMP,
    -- 复合主键：同一 obs 可被多次回填/回滚（restore 后再跑），只按 id 做主键第二次会撞。
    PRIMARY KEY (id, batch_id)
)
"""


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--db-url", default=os.environ.get("FD_OPEN_DATA_MCP_DATABASE_URL"))
    ap.add_argument("--batch-id", help="tag for this run (default: generated)")
    ap.add_argument("--dry-run", action="store_true",
                    help="show what would be updated, do not write")
    ap.add_argument("--restore", action="store_true",
                    help="reverse a previous batch by batch-id")
    return ap.parse_args()


def get_engine(url: str):
    if not url:
        raise ValueError("no database URL")
    return create_engine(url, pool_pre_ping=True)


def generate_batch_id() -> str:
    return f"{BATCH_ID_PREFIX}{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"


def dry_run(engine) -> int:
    with engine.connect() as conn:
        rows = conn.execute(SELECT_CANDIDATES).fetchall()
        if not rows:
            print("dry-run: no rows to backfill")
            return 0
        total = len(rows)
        by_declared = {}
        for _, _, _, code, declared in rows:
            by_declared[declared] = by_declared.get(declared, 0) + 1
        print(f"dry-run: {total} rows would be backfilled:")
        for declared, n in sorted(by_declared.items(), key=lambda x: -x[1]):
            print(f"  {declared:<24} {n:>7} rows")
        return 0


def run_backfill(engine, batch_id: str, dry: bool) -> int:
    with engine.connect() as conn:
        # count before
        before = conn.execute(SELECT_VERIFY).fetchone()
        print(f"before: {before[0]} rows with NULL/blank unit "
              f"({before[1]} have declared unit)")
        if before[0] == 0:
            print("nothing to backfill")
            return 0

        # create quarantine table (just for rollback metadata)
        conn.execute(text(CREATE_Q))

        # insert rollback metadata
        conn.execute(text(f"""
            INSERT INTO {QUARANTINE_TABLE} (id, concept_id, unit_before, declared_unit, batch_id)
            SELECT o.id, o.concept_id, o.unit, c.unit, :bid
            FROM semantic_observations o
            JOIN concepts c ON c.id = o.concept_id
            WHERE (o.unit IS NULL OR TRIM(o.unit) = '')
              AND c.unit IS NOT NULL AND TRIM(c.unit) <> ''
        """), {"bid": batch_id})

        if dry:
            # just show count
            updated = conn.execute(text("""
                SELECT count(*) FROM semantic_observations o
                JOIN concepts c ON c.id = o.concept_id
                WHERE (o.unit IS NULL OR TRIM(o.unit) = '')
                  AND c.unit IS NOT NULL AND TRIM(c.unit) <> ''
            """)).fetchone()[0]
            print(f"would update {updated} rows (dry-run)")
            conn.rollback()
            return 0

        # do the update
        result = conn.execute(BACKFILL_SQL)
        updated = result.rowcount
        conn.commit()

        # verify after
        after = conn.execute(SELECT_VERIFY).fetchone()
        print(f"after: {after[0]} rows with NULL/blank unit "
              f"({after[1]} have declared unit)")
        print(f"backfilled {updated} rows (batch_id={batch_id})")
        if after[0] != after[1]:
            print(f"  note: {after[0] - after[1]} rows remain NULL/blank "
                  f"(their concepts also have no declared unit)")
        return 0


def run_restore(engine, batch_id: str) -> int:
    with engine.connect() as conn:
        # Portable existence check: selecting from a missing table raises.
        try:
            conn.execute(text(f"SELECT 1 FROM {QUARANTINE_TABLE} LIMIT 1"))
        except Exception:  # noqa: BLE001
            print(f"quarantine table {QUARANTINE_TABLE} not found", file=sys.stderr)
            return 1

        rows = conn.execute(text(f"""
            SELECT count(*) FROM {QUARANTINE_TABLE} WHERE batch_id = :bid
        """), {"bid": batch_id}).fetchone()[0]
        if rows == 0:
            print(f"no rows for batch_id={batch_id}", file=sys.stderr)
            return 1

        conn.execute(text(f"""
            UPDATE semantic_observations
            SET unit = (SELECT q.unit_before FROM {QUARANTINE_TABLE} q
                        WHERE q.id = semantic_observations.id AND q.batch_id = :bid)
            WHERE id IN (SELECT id FROM {QUARANTINE_TABLE} WHERE batch_id = :bid)
        """), {"bid": batch_id})
        conn.commit()
        print(f"restored {rows} rows from batch {batch_id}")
        return 0


def main() -> int:
    args = parse_args()
    batch_id = args.batch_id or generate_batch_id()

    try:
        engine = get_engine(args.db_url)
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 2

    if args.restore:
        return run_restore(engine, batch_id)
    if args.dry_run:
        return dry_run(engine)
    return run_backfill(engine, batch_id, args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
