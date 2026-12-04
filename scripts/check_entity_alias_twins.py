"""Criterion for stock entity alias twins (change merge-stock-entity-alias-twins).

Two layers, deliberately not a constant red:

A. Functional (must be 0 failures): for every stock whose observations live only
   on a ``code#<id>`` alias, the shared resolver must include that alias in the
   bare code's read key set. This is the "generic read returns nothing" pain.
B. Structural debt (regression): count alias twins. Red only when the count
   GROWS past the recorded baseline, so the 3406 existing pairs do not hold the
   gate red forever. Each merge batch lowers the count.

Exit codes: 0 ok, 1 criterion red, 2 error.

Usage:
    python scripts/check_entity_alias_twins.py --baseline /var/lib/fd/alias-twins.json
    python scripts/check_entity_alias_twins.py --update-baseline --baseline ...
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from fd_open_data_mcp.entities.aliases import sibling_entity_ids


def _pairs(session: Session) -> list[dict]:
    alias = session.execute(text(
        "SELECT id, code FROM entities WHERE entity_type='stock' AND code LIKE '%#%'"
    )).all()
    bare = {r[1]: int(r[0]) for r in session.execute(text(
        "SELECT id, code FROM entities WHERE entity_type='stock' AND code NOT LIKE '%#%'"
    )).all()}
    out = []
    for eid, code in alias:
        base = str(code).split("#", 1)[0]
        if base in bare:
            out.append({"alias_id": int(eid), "target_id": bare[base]})
    return out


def _obs_counts(session: Session, ids: list[int]) -> dict[int, int]:
    if not ids:
        return {}
    sql = "(" + ",".join(str(int(i)) for i in ids) + ")"
    return {int(r[0]): int(r[1]) for r in session.execute(text(
        f"SELECT entity_id, count(*) FROM semantic_observations "
        f"WHERE entity_id IN {sql} GROUP BY entity_id")).all()}


def check(session: Session, baseline_path: Path | None, update: bool) -> dict:
    pairs = _pairs(session)
    alias_obs = _obs_counts(session, [p["alias_id"] for p in pairs])
    bare_obs = _obs_counts(session, [p["target_id"] for p in pairs])
    alias_only = [p for p in pairs
                  if alias_obs.get(p["alias_id"], 0) > 0 and bare_obs.get(p["target_id"], 0) == 0]

    failures = []
    for p in alias_only:
        ids = sibling_entity_ids(session, "stock", p["target_id"])
        if p["alias_id"] not in ids:
            failures.append(p)

    # Structural debt = twins that are still authoritative. A merge batch keeps
    # the alias row (never deletes it) but marks it deprecated, so the debt
    # drops as batches run without violating the no-delete rule.
    deprecated = {int(r[0]) for r in session.execute(text(
        "SELECT id FROM entities WHERE entity_type='stock' AND code LIKE '%#%' "
        "AND metadata_json->>'deprecated' = 'true'")).all()}
    active = [p for p in pairs if p["alias_id"] not in deprecated]

    result = {
        "criterion_a": {"alias_only_pairs": len(alias_only),
                        "unreadable": len(failures),
                        "failures": failures[:10]},
        "criterion_b": {"twins": len(active), "raw_twins": len(pairs)},
    }
    if baseline_path is not None:
        base = None
        if baseline_path.exists():
            base = json.loads(baseline_path.read_text()).get("twins")
        if update or base is None:
            baseline_path.parent.mkdir(parents=True, exist_ok=True)
            baseline_path.write_text(json.dumps({"twins": len(active)}))
            result["criterion_b"]["baseline"] = "updated"
            grown = False
        else:
            result["criterion_b"]["baseline"] = base
            grown = len(active) > int(base)
        result["criterion_b"]["grown"] = grown
    else:
        grown = False
    result["ok"] = not failures and not grown
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--database-url")
    ap.add_argument("--baseline")
    ap.add_argument("--update-baseline", action="store_true")
    args = ap.parse_args(argv)
    url = args.database_url or os.environ.get("FD_OPEN_DATA_MCP_DATABASE_URL")
    if not url:
        print(json.dumps({"ok": False, "error": "no database url"}))
        return 2
    try:
        engine = create_engine(url)
        with Session(engine) as session:
            result = check(session, Path(args.baseline) if args.baseline else None,
                           args.update_baseline)
    except Exception as exc:  # noqa: BLE001 - a probe reports, it does not raise
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}))
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
