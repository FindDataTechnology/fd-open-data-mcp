#!/usr/bin/env python3
"""Assert no observation's unit contradicts its concept's declared unit.

Why this exists: ``concepts.unit`` is part of a concept's five-field identity
(``concept-variable-model``), but the write path used to copy the adapter's
``unit`` as free text. Production held concept 403 ``price.close`` with
``polygon`` rows ``currency_usd`` and ``http`` rows ``NULL``; 30k+ rows across
``%`` / ``cny_per_ton`` / ``currency_cny`` concepts declared a unit and stored
NULL. The write gate (``fetch/cache.py::_resolve_write_unit``) stops producing
those; this reader makes any that remain (or that a bypassing writer creates)
machine-checkable daily.

A mismatch is any observation of a concept whose declared ``unit`` is non-empty
but whose row ``unit`` is NULL/blank or a different string. Concepts that
declare no unit are reported as ``undeclared`` (neither red nor fabricated).

Usage:
    python scripts/check_observation_unit_consistency.py --db-url <dsn>
    python scripts/check_observation_unit_consistency.py --db-url <dsn> --json

Exit codes: 0 = no mismatch; 1 = mismatch (red); 2 = database unreachable.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from sqlalchemy import create_engine, text

MISMATCHES = text("""
    SELECT c.code, o.source_used, o.unit, count(*)
    FROM semantic_observations o
    JOIN concepts c ON c.id = o.concept_id
    WHERE c.unit IS NOT NULL AND TRIM(c.unit) <> ''
      AND (o.unit IS NULL OR TRIM(o.unit) <> TRIM(c.unit))
    GROUP BY 1, 2, 3
    ORDER BY 4 DESC
""")

UNDECLARED = text("""
    SELECT DISTINCT code FROM concepts
    WHERE unit IS NULL OR TRIM(unit) = ''
    ORDER BY code
""")


def find_mismatches(conn) -> list[tuple[str, str, str | None, int]]:
    return [tuple(r) for r in conn.execute(MISMATCHES)]


def undeclared_concepts(conn) -> list[str]:
    return [r[0] for r in conn.execute(UNDECLARED)]


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--db-url",
                    default=os.environ.get("FD_OPEN_DATA_MCP_DATABASE_URL"))
    ap.add_argument("--json", action="store_true",
                    help="emit the full report as JSON")
    args = ap.parse_args()
    if not args.db_url:
        ap.error("no database URL: pass --db-url or set FD_OPEN_DATA_MCP_DATABASE_URL")

    try:
        engine = create_engine(args.db_url, pool_pre_ping=True)
        with engine.connect() as conn:
            if conn.dialect.name == "postgresql":
                conn.execute(text("SET statement_timeout = 600000"))
            mismatches = find_mismatches(conn)
            undeclared = undeclared_concepts(conn)
    except Exception as e:  # noqa: BLE001
        print(json.dumps({"state": "UNKNOWN",
                          "reason": f"query failed: {type(e).__name__}: {e}"},
                         ensure_ascii=False), file=sys.stderr)
        return 2

    report = {
        "state": "RED" if mismatches else "OK",
        "mismatches": [
            {"concept": code, "source": src, "unit": unit, "rows": n}
            for code, src, unit, n in mismatches
        ],
        "undeclared_concepts": undeclared,
    }
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        total = sum(r[3] for r in mismatches)
        print(f"observations whose unit contradicts the concept's declared unit: {total}")
        for code, src, unit, n in mismatches:
            print(f"  {code:<40} source={src:<20} unit={unit!r:<24} {n:>7} rows")
        if undeclared:
            print(f"concepts with no declared unit (left as-is, not fabricated): "
                  f"{len(undeclared)}")
            for code in undeclared[:10]:
                print(f"  {code}")

    if mismatches:
        print("FAIL: an observation's unit differs from its concept's declared unit "
              "— a writer bypassed the write gate or a source uses a dialect unit",
              file=sys.stderr)
        return 1
    print("OK: every observation matches its concept's declared unit")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
