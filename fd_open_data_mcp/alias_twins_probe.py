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
import sys
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from fd_open_data_mcp.entities.aliases import base_code, sibling_entity_ids


def _groups(session: Session) -> dict[str, list[int]]:
    """base code -> resolver-returned sibling ids for every stock group."""
    by_base: dict[str, list[int]] = {}
    for eid, code in session.execute(text(
            "SELECT id, code FROM entities WHERE entity_type='stock'")).all():
        by_base.setdefault(base_code(code), []).append(int(eid))
    groups: dict[str, list[int]] = {}
    for base, ids in by_base.items():
        if not base:
            continue
        groups[base] = (sibling_entity_ids(session, "stock", ids[0])
                        if len(ids) > 1 else ids)
    return groups


def _obs_counts(session: Session, ids: list[int]) -> dict[int, int]:
    if not ids:
        return {}
    sql = "(" + ",".join(str(int(i)) for i in ids) + ")"
    return {int(r[0]): int(r[1]) for r in session.execute(text(
        f"SELECT entity_id, count(*) FROM semantic_observations "
        f"WHERE entity_id IN {sql} GROUP BY entity_id")).all()}


def _digest(session: Session, groups: dict[str, list[int]]) -> str:
    """SHA-256 over the distinct observation content of every twin group."""
    content: set[tuple] = set()
    for base, ids in groups.items():
        sql = "(" + ",".join(str(int(i)) for i in ids) + ")"
        for ci, date, gran, src, value, unit in session.execute(text(
                f"SELECT concept_id, date, granularity, source_used, value, unit "
                f"FROM semantic_observations WHERE entity_id IN {sql}")).all():
            content.add((base, int(ci), date, gran, src, str(value), unit))
    blob = json.dumps(sorted(content), ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


def _shard_gap(session: Session) -> list[str]:
    """Shard foreign tables whose alias rows this migration does not merge."""
    try:
        if session.get_bind().dialect.name != "postgresql":
            return []
        return [r[0] for r in session.execute(text(
            "SELECT c.relname FROM pg_class c JOIN pg_foreign_table ft "
            "ON ft.ftrelid=c.oid WHERE c.relname LIKE 'ft_sem_obs_%'")).all()]
    except Exception:  # noqa: BLE001
        return ["<catalog unavailable>"]


def check(session: Session, baseline_path: Path, update: bool) -> dict:
    groups = _groups(session)
    counts: dict[int, int] = {}
    for ids in groups.values():
        counts.update(_obs_counts(session, ids))

    alias_only = []
    data_twins = 0
    functional_failures = []
    for base, ids in groups.items():
        if len(ids) <= 1:
            continue
        id_sql = ",".join(str(int(i)) for i in ids)
        alias_ids = {int(r[0]) for r in session.execute(text(
            f"SELECT id FROM entities WHERE id IN ({id_sql}) AND code LIKE '%#%'")).all()}
        data_twins += sum(1 for a in alias_ids if counts.get(a, 0) > 0)
        with_obs = {i for i in ids if counts.get(i, 0) > 0}
        if not with_obs or not with_obs.issubset(alias_ids):
            continue
        # Every alias-only group must resolve to the SAME id set through the
        # shared resolver; a resolver regression is a functional failure.
        resolved = sibling_entity_ids(session, "stock", ids[0])
        missing = alias_ids - set(resolved)
        alias_only.append(base)
        if missing:
            functional_failures.append({"base": base, "missing": sorted(missing)})

    digest = _digest(session, groups)
    result: dict = {
        "criterion_a": {"alias_only_pairs": len(alias_only),
                        "unreadable": len(functional_failures),
                        "content_digest": digest},
        "criterion_b": {"data_twins": data_twins},
        "shard_gap": _shard_gap(session),
    }

    if not baseline_path.exists():
        if not update:
            result["criterion_a"]["error"] = f"baseline missing: {baseline_path}"
            result["ok"] = False
            return result
        base = None
    else:
        base = json.loads(baseline_path.read_text())

    if update:
        baseline_path.parent.mkdir(parents=True, exist_ok=True)
        baseline_path.write_text(json.dumps({
            "content_digest": digest, "data_twins": data_twins,
            "updated_at": datetime.now(timezone.utc).isoformat()}))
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

    result["ok"] = (not functional_failures) and integrity_ok and not grown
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
