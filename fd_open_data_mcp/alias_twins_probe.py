"""Criterion for stock entity alias twins (change merge-stock-entity-alias-twins).

Rejection-hardened (2026-12-04):

A. Functional + integrity (must pass):
   - every alias-only pair resolves through the shared resolver (not a hand-rolled
     ``LIKE`` re-derivation);
   - a content digest over the resolver union of every twin group (concept, date,
     granularity, source, value, unit) MUST equal the pre-merge baseline. Deleting
     or losing one observation changes the digest -> red. This cannot be gamed by
     flipping a deprecation flag.
B. Structural debt (regression, fixed baseline):
   - counts alias entities that STILL hold observations (data-bearing twins), not
     the deprecated flag;
   - the baseline file is required. A missing baseline is RED, never auto-written;
     only ``--update-baseline`` writes it. Grows -> red.

Exit codes: 0 ok, 1 criterion red, 2 error.

Usage:
    python -m fd_open_data_mcp.alias_twins_probe --baseline /var/lib/fd/alias-twins.json
    python -m fd_open_data_mcp.alias_twins_probe --baseline ... --update-baseline   # pre-merge
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from fd_open_data_mcp.entities.aliases import base_code, sibling_entity_ids


def _groups(session: Session) -> tuple[dict[str, list[int]], set[int]]:
    """(base code -> sibling ids, alias entity ids).

    Groups by the resolver's documented base-code rule in ONE query. The
    resolver itself is exercised on the alias-only groups below; calling it for
    all 3,406 groups made the daily reader exceed its 15-minute deadline
    (measured 2026-12-04).
    """
    by_base: dict[str, list[int]] = {}
    alias_ids: set[int] = set()
    for eid, code in session.execute(text(
            "SELECT id, code FROM entities WHERE entity_type='stock'")).all():
        eid = int(eid)
        if "#" in str(code):
            alias_ids.add(eid)
        by_base.setdefault(base_code(code), []).append(eid)
    # Only base codes with more than one entity are twin groups; singletons have
    # no resolver union to digest, and including them makes the daily probe scan
    # every stock observation (OOM after the 2026-12-29 centralized backfill).
    return {b: ids for b, ids in by_base.items() if b and len(ids) > 1}, alias_ids


def _naive_dt(value) -> datetime | None:
    """Normalize a DB value (datetime or ISO string, tz-aware or not) to naive UTC."""
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if getattr(value, "tzinfo", None) is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _scan(session: Session, groups: dict[str, list[int]],
          before: datetime | None = None) -> tuple[dict[int, int], str]:
    """One scan: per-entity counts + SHA-256 over distinct group content.

    ``counts`` covers all current rows (criterion B debt). ``content``/digest is
    limited to rows fetched at or before ``before`` — the baseline vintage — so
    legitimate new ingestion does not turn the loss criterion red; deleting or
    changing one baseline-vintage observation still does.

    A single chunked query instead of one query per twin group — the daily
    reader must finish in seconds, and 3406 group queries over a tunnel do not.
    """
    id_to_base: dict[int, str] = {}
    for base, ids in groups.items():
        for i in ids:
            id_to_base[int(i)] = base
    all_ids = sorted(id_to_base)
    counts: dict[int, int] = {}
    content: set[tuple] = set()
    for start in range(0, len(all_ids), 2000):
        chunk = all_ids[start:start + 2000]
        sql = "(" + ",".join(str(i) for i in chunk) + ")"
        for eid, ci, date, gran, src, value, unit, fetched in session.execute(text(
                f"SELECT entity_id, concept_id, date, granularity, source_used, "
                f"value, unit, fetched_at "
                f"FROM semantic_observations WHERE entity_id IN {sql}")).all():
            eid = int(eid)
            counts[eid] = counts.get(eid, 0) + 1
            fetched = _naive_dt(fetched)
            if before is None or fetched is None or fetched <= before:
                content.add((id_to_base[eid], int(ci), date, gran, src,
                             str(value), unit))
    blob = json.dumps(sorted(content), ensure_ascii=False, default=str)
    return counts, hashlib.sha256(blob.encode()).hexdigest()


_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _shard_tables(session: Session) -> list[str]:
    dialect = session.get_bind().dialect.name
    try:
        if dialect == "postgresql":
            names = [r[0] for r in session.execute(text(
                "SELECT c.relname FROM pg_class c JOIN pg_foreign_table ft "
                "ON ft.ftrelid=c.oid WHERE c.relname LIKE 'ft_sem_obs_%'")).all()]
        elif dialect == "sqlite":
            names = [r[0] for r in session.execute(text(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name LIKE 'ft_sem_obs_%'")).all()]
        else:
            return []
    except Exception:  # noqa: BLE001
        return []
    return [n for n in names if _IDENT.match(str(n))]


def _shard_alias_rows(session: Session, alias_ids: set[int]) -> dict:
    """Alias-keyed rows held ONLY in shard foreign tables (migration gap).

    A non-zero (or unverifiable) count means the probe MUST NOT be green: the
    migration did not merge those rows and this script cannot see them. The
    alias ids are inlined (integers) so Postgres can push the filter down to the
    shard; a subquery against ``entities`` was not pushed and timed out.
    """
    if not alias_ids:
        return {}
    # One IN list of all 3,406 ids makes the compressed shard planner expand an
    # OR over every id for every chunk (~855k terms); xinru3's 2.3GiB container
    # gets OOM-killed and the probe can never verify it. Chunking the id list
    # keeps each plan bounded; the sum is the same count.
    sorted_ids = sorted(int(i) for i in alias_ids)
    out: dict = {}
    for name in _shard_tables(session):
        try:
            if session.get_bind().dialect.name == "postgresql":
                session.execute(text("SET statement_timeout = '120000'"))
            total = 0
            for start in range(0, len(sorted_ids), 100):
                ids = "(" + ",".join(
                    str(i) for i in sorted_ids[start:start + 100]) + ")"
                total += int(session.execute(text(
                    f"SELECT count(*) FROM {name} WHERE entity_type='stock' "
                    f"AND entity_id IN {ids}"
                )).scalar() or 0)
            out[name] = total
        except Exception as exc:  # noqa: BLE001 - unknown is NOT green
            try:
                session.rollback()
            except Exception:  # noqa: BLE001
                pass
            out[name] = f"unverifiable: {type(exc).__name__}"
    return out


def _baseline_vintage(updated_at: str | None) -> datetime | None:
    if not updated_at:
        return None
    dt = datetime.fromisoformat(updated_at)
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def check(session: Session, baseline_path: Path, update: bool) -> dict:
    groups, all_alias_ids = _groups(session)
    base = json.loads(baseline_path.read_text()) if baseline_path.exists() else None
    if update:
        # Pin the vintage BEFORE scanning so the digest and the stored cutoff
        # describe the same row set.
        cutoff = datetime.now(timezone.utc).replace(tzinfo=None)
        counts, digest = _scan(session, groups, cutoff)
    else:
        if base is None:
            return {"ok": False,
                    "criterion_a": {"error": f"baseline missing: {baseline_path}"}}
        counts, digest = _scan(session, groups,
                               _baseline_vintage(base.get("updated_at")))

    alias_only = []
    data_twins = 0
    functional_failures = []
    for base_code_key, ids in groups.items():
        if len(ids) <= 1:
            continue
        alias_ids = all_alias_ids.intersection(ids)
        data_twins += sum(1 for a in alias_ids if counts.get(a, 0) > 0)
        with_obs = {i for i in ids if counts.get(i, 0) > 0}
        if not with_obs or not with_obs.issubset(alias_ids):
            continue
        # Every alias-only group must resolve to the SAME id set through the
        # shared resolver; a resolver regression is a functional failure.
        resolved = sibling_entity_ids(session, "stock", ids[0])
        missing = alias_ids - set(resolved)
        alias_only.append(base_code_key)
        if missing:
            functional_failures.append({"base": base_code_key, "missing": sorted(missing)})
    shard_rows = _shard_alias_rows(session, all_alias_ids)
    shard_ok = all(isinstance(v, int) and v == 0 for v in shard_rows.values())
    result: dict = {
        "criterion_a": {"alias_only_pairs": len(alias_only),
                        "unreadable": len(functional_failures),
                        "content_digest": digest},
        "criterion_b": {"data_twins": data_twins},
        "shard_alias_rows": shard_rows,
        "shard_ok": shard_ok,
    }

    if update:
        baseline_path.parent.mkdir(parents=True, exist_ok=True)
        baseline_path.write_text(json.dumps({
            "content_digest": digest, "data_twins": data_twins,
            "updated_at": cutoff.replace(tzinfo=timezone.utc).isoformat()}))
        result["criterion_a"]["baseline"] = "updated"
        result["criterion_b"]["baseline"] = "updated"
        grown = False
        integrity_ok = True
    else:
        integrity_ok = base.get("content_digest") == digest
        result["criterion_a"]["integrity_ok"] = integrity_ok
        result["criterion_b"]["baseline"] = base.get("data_twins")
        grown = data_twins > int(base.get("data_twins") or 0)
        result["criterion_b"]["grown"] = grown

    result["ok"] = (not functional_failures) and integrity_ok and not grown and shard_ok
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--database-url")
    ap.add_argument("--baseline", required=True)
    ap.add_argument("--update-baseline", action="store_true")
    args = ap.parse_args(argv)
    url = args.database_url or os.environ.get("FD_OPEN_DATA_MCP_DATABASE_URL")
    if not url:
        print(json.dumps({"ok": False, "error": "no database url"}))
        return 2
    try:
        engine = create_engine(url)
        with Session(engine) as session:
            result = check(session, Path(args.baseline), args.update_baseline)
    except Exception as exc:  # noqa: BLE001 - a probe reports, it does not raise
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}))
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
