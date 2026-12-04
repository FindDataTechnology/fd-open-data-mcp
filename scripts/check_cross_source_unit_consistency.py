#!/usr/bin/env python3
"""跨源单位一致性判据（每日 reader）。

对每个被多源服务的概念，报各源 `unit` 不一致（含 NULL）的差异。
只有声明了单位的概念才纳入检查；声明为空的留空并登记为「未声明单位」。

Usage:
    python scripts/check_cross_source_unit_consistency.py --db-url <dsn>
    python scripts/check_cross_source_unit_consistency.py --db-url <dsn> --json

Exit codes: 0 = OK（无异单位 / 无多源概念）；1 = RED（有异单位）；2 = UNKNOWN（库不可达）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from sqlalchemy import create_engine, text

MULTI_SOURCE_WITH_DECLARED = text("""
    WITH multi AS (
        SELECT concept_id
        FROM semantic_observations
        GROUP BY concept_id
        HAVING count(DISTINCT source_used) > 1
    )
    SELECT c.id AS concept_id, c.code, c.unit AS declared_unit,
           o.source_used, o.unit AS observed_unit, count(*) AS n_rows
    FROM semantic_observations o
    JOIN concepts c ON c.id = o.concept_id
    JOIN multi m ON m.concept_id = o.concept_id
    WHERE c.unit IS NOT NULL AND TRIM(c.unit) <> ''
    GROUP BY 1, 2, 3, 4, 5
    ORDER BY 1, 3, 4, 5
""")

UNDECLARED_MULTI = text("""
    WITH multi AS (
        SELECT concept_id
        FROM semantic_observations
        GROUP BY concept_id
        HAVING count(DISTINCT source_used) > 1
    )
    SELECT c.id, c.code, o.source_used, o.unit, count(*)
    FROM semantic_observations o
    JOIN concepts c ON c.id = o.concept_id
    JOIN multi m ON m.concept_id = o.concept_id
    WHERE c.unit IS NULL OR TRIM(c.unit) = ''
    GROUP BY 1, 2, 3, 4
    ORDER BY 1, 3
""")


def find_cross_source_mismatches(conn):
    """Return (mismatches, undeclared) for multi-source concepts.

    ``mismatches`` is a list of dicts for concepts with a declared unit whose
    sources disagree; NULL/blank counts as a distinct unit.
    """
    from collections import defaultdict

    multi = conn.execute(MULTI_SOURCE_WITH_DECLARED).fetchall()
    undeclared = conn.execute(UNDECLARED_MULTI).fetchall()

    by_concept = defaultdict(list)
    for cid, code, declared, src, unit, n in multi:
        by_concept[(cid, code, declared)].append((src, unit, n))

    mismatches = []
    for (cid, code, declared), srcs in by_concept.items():
        norm_units = {u if u is not None and u.strip() else "NULL" for _, u, _ in srcs}
        if len(norm_units) > 1:
            mismatches.append({
                "concept_id": cid,
                "code": code,
                "declared_unit": declared,
                "sources": [
                    {"source": s, "unit": u, "rows": n}
                    for s, u, n in sorted(srcs)
                ],
            })
    return mismatches, undeclared


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--db-url",
                    default=os.environ.get("FD_OPEN_DATA_MCP_DATABASE_URL"))
    ap.add_argument("--json", action="store_true",
                    help="emit the full report as JSON")
    return ap.parse_args()


def main() -> int:
    args = parse_args()
    if not args.db_url:
        print(json.dumps({"state": "UNKNOWN", "reason": "FD_OPEN_DATA_MCP_DATABASE_URL unset"},
                         ensure_ascii=False), file=sys.stderr)
        return 2

    try:
        engine = create_engine(args.db_url, pool_pre_ping=True)
        with engine.connect() as conn:
            if conn.dialect.name == "postgresql":
                conn.execute(text("SET statement_timeout = 600000"))
            mismatches, undeclared = find_cross_source_mismatches(conn)
    except Exception as e:  # noqa: BLE001
        print(json.dumps({"state": "UNKNOWN",
                          "reason": f"query failed: {type(e).__name__}: {e}"},
                         ensure_ascii=False), file=sys.stderr)
        return 2

    report = {
        "state": "RED" if mismatches else "OK",
        "mismatches": mismatches,
        "undeclared_multi_source": [
            {"concept_id": cid, "code": code, "source": s, "unit": u, "rows": n}
            for cid, code, s, u, n in undeclared
        ],
    }

    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        total_mismatch_concepts = len(mismatches)
        print(f"cross-source unit mismatches (concepts with declared unit): {total_mismatch_concepts}")
        for m in mismatches:
            print(f"  {m['code']:<40} declared={m['declared_unit']:<20}")
            for s in m['sources']:
                print(f"    source={s['source']:<20} unit={s['unit']!r:<24} {s['rows']:>7} rows")
        if undeclared:
            print(f"multi-source concepts with NO declared unit (left as-is): "
                  f"{len(set(u[0] for u in undeclared))}")
            for cid, code, s, u, n in undeclared[:10]:
                print(f"  {code:<40} source={s:<20} unit={u!r:<24} {n:>7} rows")

    if mismatches:
        print("FAIL: a concept served by multiple sources has observations "
              "with different units — dispatch failover may return wrong-unit values",
              file=sys.stderr)
        return 1
    print("OK: all multi-source concepts have consistent units")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
