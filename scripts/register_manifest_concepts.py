#!/usr/bin/env python
"""Register manifest-declared Variables into the canonical semantic layer.

Reads the 5-tuple `concepts:` blocks of `fd-industry-data/spiders/*/manifest.yaml`
(concept / entity_type / measure / unit / frequency) and idempotently upserts
each as a `concepts` row, assigning a concept family via the same
`derive_family_code` / `ensure_family` rules the vocabulary uses (curated
families win, longest segment prefix first).

Identity is the five-tuple, so re-running is a no-op; a tuple that already
exists is left untouched. `--dry-run` prints the plan and touches no DB.

Usage (canonical DB via FD_OPEN_DATA_MCP_DATABASE_URL):
    python3 scripts/register_manifest_concepts.py --dry-run
    python3 scripts/register_manifest_concepts.py --manifests-dir ../fd-industry-data/spiders
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from collections import defaultdict
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO))

DEFAULT_MANIFESTS = _REPO.parent / "fd-industry-data" / "spiders"
FAMILY_MAP = _REPO / "scripts" / "data" / "concept_family_map.json"
FIELDS = ("concept", "entity_type", "measure", "unit", "frequency")


def load_family_map() -> dict:
    import json
    return json.loads(FAMILY_MAP.read_text(encoding="utf-8"))


def plan_rows(manifests_dir: Path) -> dict:
    """Pure plan: {five-tuple -> sources} from the manifests. No DB, no writes."""
    import yaml

    rows: dict[tuple, set] = defaultdict(set)
    for mf in sorted(manifests_dir.glob("*/manifest.yaml")):
        doc = yaml.safe_load(mf.read_text(encoding="utf-8")) or {}
        for c in doc.get("concepts") or []:
            if not all(c.get(f) for f in FIELDS):
                continue
            key = tuple(str(c[f]) for f in FIELDS)
            rows[key].add(mf.parent.name)
    return dict(rows)


def assign_families(keys) -> dict[tuple, str]:
    """five-tuple -> family id: curated prefix map first, then vocabulary rules."""
    from fd_open_data_mcp.semantic.concepts import _vocabulary_families, derive_family_code

    prefix_map = load_family_map()["prefix_family"]
    fams = _vocabulary_families()
    out = {}
    for k in keys:
        prefix = k[0].split(".", 1)[0]
        out[k] = prefix_map.get(prefix) or derive_family_code(k[0], fams)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--manifests-dir", default=str(DEFAULT_MANIFESTS))
    ap.add_argument("--database-url", default=os.environ.get("FD_OPEN_DATA_MCP_DATABASE_URL"))
    ap.add_argument("--source", default="manifest-concepts")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    rows = plan_rows(Path(args.manifests_dir))
    fam_map = load_family_map()
    labels = fam_map["families"]
    families = assign_families(rows)
    fam_counts: dict[str, int] = defaultdict(int)
    for f in families.values():
        fam_counts[f] += 1

    print(f"manifests={len({s for v in rows.values() for s in v})} "
          f"variables={len(rows)} families={len(fam_counts)}")
    for fam, n in sorted(fam_counts.items(), key=lambda x: -x[1]):
        print(f"  family {fam}: {n}")
    if args.dry_run:
        for key in sorted(rows):
            print(f"  [plan] {key[0]} {key[1]} {key[2]} {key[3]} {key[4]} -> {families[key]}")
        print("\ndry_run=True (no DB touched)")
        return 0

    if not args.database_url:
        raise SystemExit("未设置 FD_OPEN_DATA_MCP_DATABASE_URL（或用 --database-url）")
    from fd_open_data_mcp.db import Database
    from fd_open_data_mcp.models import Concept, ConceptFamily

    session = Database(args.database_url).get_session()
    created = existed = 0
    try:
        for fam in fam_counts:
            if session.query(ConceptFamily).filter_by(code=fam).first() is None:
                meta = labels.get(fam, {})
                session.add(ConceptFamily(code=fam, name_en=meta.get("name_en", fam),
                                          name_zh=meta.get("name_zh", fam)))
                session.flush()
        for key in sorted(rows):
            code, entity_type, measure, unit, frequency = key
            hit = session.query(Concept).filter_by(
                code=code, entity_type=entity_type, measure=measure,
                unit=unit, frequency=frequency,
            ).first()
            if hit is None:
                session.add(Concept(
                    code=code, entity_type=entity_type, measure=measure, unit=unit,
                    frequency=frequency, concept_code=families[key],
                    source=args.source, verified=True,
                ))
                created += 1
            else:
                existed += 1
        session.commit()
    finally:
        session.close()
    print(f"\ncreated={created} existed={existed} dry_run=False")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
