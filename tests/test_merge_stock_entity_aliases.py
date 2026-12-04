"""Reversibility drill for the alias merge script (change merge-stock-entity-alias-twins).

Runs apply -> rollback on a throwaway SQLite database: every moved row must come
back and the alias entity's data must be intact, proving the migration is
reversible before it is ever pointed at a real database.
"""
from __future__ import annotations

import importlib.util
from datetime import datetime, timezone
from pathlib import Path

from fd_open_data_mcp.models import Concept, Entity, EntitySourceIdentifier, SemanticObservation

_SCRIPT = Path(__file__).parent.parent / "scripts" / "merge_stock_entity_aliases.py"


def _load():
    spec = importlib.util.spec_from_file_location("merge_aliases", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _seed(session) -> tuple[int, int, int]:
    c = Concept(code="financials.revenue", entity_type="stock",
                frequency="yearly", unit="CNY", verified=True)
    bare = Entity(entity_type="stock", code="300502", name_zh="新易盛")
    alias = Entity(entity_type="stock", code="300502#5409", name_zh="新易盛")
    session.add_all([c, bare, alias])
    session.commit()
    session.add(SemanticObservation(
        concept_id=c.id, entity_type="stock", entity_id=alias.id, date="2025-12-31",
        granularity="year", value="13", unit="CNY", source_used="akshare",
        fetched_at=datetime.now(timezone.utc)))
    session.add(EntitySourceIdentifier(entity_type="stock", entity_id=alias.id,
                                       source="edgar", identifier="300502"))
    session.commit()
    return bare.id, alias.id, c.id


def test_apply_then_rollback_restores_rows(session, tmp_path):
    mod = _load()
    bare_id, alias_id, concept_id = _seed(session)
    engine = session.get_bind()

    stats = mod.apply(engine, tmp_path)
    assert stats["pairs"] == 1 and stats["moved"] == 2

    session.expire_all()
    obs = session.query(SemanticObservation).filter_by(concept_id=concept_id).one()
    assert obs.entity_id == bare_id
    assert session.get(Entity, alias_id).metadata_json["deprecated"] is True
    assert session.query(EntitySourceIdentifier).filter_by(entity_id=alias_id).count() == 0
    snap = tmp_path / f"{stats['batch_id']}.json"
    assert snap.exists(), "snapshot must be written before any mutation"

    back = mod.rollback(engine, stats["batch_id"])
    assert back["restored"] == 2
    session.expire_all()
    obs = session.query(SemanticObservation).filter_by(concept_id=concept_id).one()
    assert obs.entity_id == alias_id
    assert session.query(EntitySourceIdentifier).filter_by(entity_id=alias_id).count() == 1
    assert session.get(Entity, alias_id).metadata_json in (None, {})


def test_differing_value_is_kept_as_conflict(session, tmp_path):
    """A collision with a DIFFERENT value must never be deleted (2026-12-04 rejection)."""
    mod = _load()
    bare_id, alias_id, concept_id = _seed(session)
    session.add(SemanticObservation(
        concept_id=concept_id, entity_type="stock", entity_id=bare_id, date="2025-12-31",
        granularity="year", value="12", unit="CNY", source_used="akshare",
        fetched_at=datetime.now(timezone.utc)))
    session.commit()
    engine = session.get_bind()

    stats = mod.apply(engine, tmp_path)
    assert stats["conflict"] == 1 and stats["dropped"] == 0
    session.expire_all()
    alias_obs = session.query(SemanticObservation).filter_by(entity_id=alias_id).one()
    assert alias_obs.value == "13", "differing alias value must survive"
    assert session.query(SemanticObservation).filter_by(entity_id=bare_id).one().value == "12"
    # An alias that still holds a conflict is NOT deprecated.
    assert (session.get(Entity, alias_id).metadata_json or {}).get("deprecated") is not True


def test_reapply_skips_deprecated_aliases(session, tmp_path):
    mod = _load()
    _bare, alias_id, _c = _seed(session)
    alias = session.get(Entity, alias_id)
    alias.metadata_json = {"deprecated": True}
    session.commit()
    with session.get_bind().connect() as conn:
        assert mod._pairs(conn) == []
