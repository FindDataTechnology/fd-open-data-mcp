"""Check that every live Variable references a materialized concept family.

The authority is the **materialized** ``concept_families`` table, not the
shipped vocabulary ids: a ``concept_code`` is conformant only if a row with that
code exists. This catches both blind spots the old gate had:

  * ``concept_code IS NULL/''`` on a non-deprecated Variable — it has no family
    at all (``list_concepts(concept_family=...)`` drops it silently);
  * a ``concept_code`` whose family row was never materialized (e.g. a
    vocabulary id that the seed never wrote, or a stale hand-written code).

Deprecated rows are legacy history and intentionally out of scope (the
``restore-concept-family-integrity`` change does not rewrite them).

Importable core (used by tests and CI):

    from check_vocabulary_conformance import conformance_problems
    problems = conformance_problems(engine)   # [] == conformant

CLI usage:

    FD_OPEN_DATA_MCP_DATABASE_URL=postgresql://... \\
        python scripts/check_vocabulary_conformance.py
    python scripts/check_vocabulary_conformance.py --self-test

Exit codes: 0 = conformant (or nothing to check), 1 = violations found,
2 = misuse (no database URL configured) or self-test failure.

A database without a ``concepts`` table (pre-adoption, migrations never run)
is not a conformance violation: the CLI prints a notice and exits 0.
"""
from __future__ import annotations

import os
import sys
from collections import Counter

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Engine

from fd_open_data_protocol.vocabulary import load_vocabulary

# How many offending values/rows to spell out before collapsing to a count.
SAMPLE_LIMIT = 20

CONCEPTS_TABLE = "concepts"
FAMILIES_TABLE = "concept_families"


def conformance_problems(engine: Engine, *, sample_limit: int = SAMPLE_LIMIT) -> list[str]:
    """Return a list of human-readable conformance problems (empty == conformant).

    Every non-deprecated ``concepts`` row must carry a non-empty
    ``concept_code`` whose value exists as a code in ``concept_families``.
    NULL/empty codes are reported as one aggregated problem; codes with no
    family row are reported per value (capped at ``sample_limit`` with a final
    count line). Dialect-agnostic: works on PostgreSQL and SQLite.

    A missing ``concepts`` table (pre-adoption database) yields no problems —
    there is no vocabulary-bearing content to check.
    """
    if not concepts_table_exists(engine):
        return []
    version = getattr(load_vocabulary(), "version", "unknown")
    if not inspect(engine).has_table(FAMILIES_TABLE):
        return [
            f"table '{FAMILIES_TABLE}' is missing — cannot resolve any "
            "concepts.concept_code to a materialized concept family"
        ]

    offenders: Counter[str] = Counter()          # concept_code -> row count
    samples: dict[str, list[str]] = {}           # concept_code -> up to 3 concept codes
    null_samples: list[str] = []
    null_count = 0
    with engine.connect() as conn:
        family_codes = {row[0] for row in conn.execute(
            text(f"SELECT code FROM {FAMILIES_TABLE}")
        )}
        rows = conn.execute(text(
            f"SELECT id, code, concept_code FROM {CONCEPTS_TABLE} "
            "WHERE deprecated IS NOT TRUE"
        ))
        for row in rows:
            code = row.concept_code
            if code is None or not str(code).strip():
                null_count += 1
                if len(null_samples) < sample_limit:
                    null_samples.append(f"{row.code}#id={row.id}")
            elif code not in family_codes:
                offenders[code] += 1
                samples.setdefault(code, [])
                if len(samples[code]) < 3:
                    samples[code].append(f"{row.code}#id={row.id}")

    problems: list[str] = []
    if null_count:
        problems.append(
            f"{null_count} non-deprecated concept(s) have NULL/empty concept_code "
            f"(no concept family; every Variable must reference a row in '{FAMILIES_TABLE}'); "
            f"e.g. {', '.join(null_samples)}"
        )
    for bad_code in sorted(offenders):
        examples = ", ".join(samples.get(bad_code, []))
        problems.append(
            f"concepts.concept_code '{bad_code}' has no materialized concept family "
            f"in '{FAMILIES_TABLE}' (vocabulary version {version}) "
            f"({offenders[bad_code]} row(s); e.g. {examples})"
        )
    if len(problems) > sample_limit:
        extra = len(problems) - sample_limit
        problems = problems[:sample_limit]
        problems.append(
            f"...and {extra} more offending concept_code value(s) against "
            f"vocabulary version {version}"
        )
    return problems


def concepts_table_exists(engine: Engine) -> bool:
    """True if the ``concepts`` table is present (False on pre-adoption DBs)."""
    return inspect(engine).has_table(CONCEPTS_TABLE)


def _self_test() -> bool:
    """Prove both negative arms fire and the clean case passes (no DB needed)."""
    from sqlalchemy import create_engine as _create_engine

    def _engine(concepts: list[tuple], families: list[str]):
        eng = _create_engine("sqlite://")
        with eng.begin() as conn:
            conn.execute(text(
                "CREATE TABLE concept_families (code VARCHAR(128) PRIMARY KEY)"))
            conn.execute(text(
                "CREATE TABLE concepts (id INTEGER PRIMARY KEY, code VARCHAR(128), "
                "concept_code VARCHAR(128), deprecated BOOLEAN DEFAULT 0)"))
            for fcode in families:
                conn.execute(text("INSERT INTO concept_families (code) VALUES (:c)"),
                             {"c": fcode})
            for cid, ccode, fam in concepts:
                conn.execute(text(
                    "INSERT INTO concepts (id, code, concept_code, deprecated) "
                    "VALUES (:id, :code, :fam, 0)"),
                    {"id": cid, "code": ccode, "fam": fam})
        return eng

    arms: list[tuple[str, list[str], bool]] = []

    # Arm 1: a NULL concept_code — the old gate's WHERE skipped it (green).
    eng = _engine([(1, "test.null", None)], ["Present"])
    probs = conformance_problems(eng)
    arms.append(("null concept_code is flagged", probs, any("NULL/empty" in p for p in probs)))
    eng.dispose()

    # Arm 2: a code with no materialized family — the old gate compared against
    # the shipped vocabulary, so an unmaterialized declared id passed (green).
    eng = _engine([(1, "test.orphan", "MissingFamily")], ["Present"])
    probs = conformance_problems(eng)
    arms.append(("unmaterialized family is flagged", probs,
                 any("MissingFamily" in p for p in probs)))
    eng.dispose()

    # Arm 3: clean — every live Variable points at a materialized family.
    eng = _engine([(1, "test.ok", "Present")], ["Present"])
    probs = conformance_problems(eng)
    arms.append(("materialized family is clean", probs, probs == []))
    eng.dispose()

    ok = True
    for label, probs, passed in arms:
        print(f"{'PASS' if passed else 'FAIL'}: {label}")
        if not passed:
            ok = False
            for p in probs:
                print(f"  - {p}")
    return ok


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if "--self-test" in argv:
        return 0 if _self_test() else 2

    url = os.environ.get("FD_OPEN_DATA_MCP_DATABASE_URL")
    if not url:
        print("FD_OPEN_DATA_MCP_DATABASE_URL is not set — nothing to check.", file=sys.stderr)
        return 2

    engine = create_engine(url)
    try:
        if not concepts_table_exists(engine):
            print(
                f"note: table '{CONCEPTS_TABLE}' not found (pre-adoption database?) "
                "— no vocabulary-bearing content to check"
            )
            return 0

        problems = conformance_problems(engine)
        version = getattr(load_vocabulary(), "version", "unknown")
        if not problems:
            print(
                "OK: every non-deprecated concept_code resolves to a materialized "
                f"concept family (vocabulary {version})"
            )
            return 0

        print(f"FAIL: {len(problems)} problem(s) (vocabulary version {version}):")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
