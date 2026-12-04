"""Alias twins of stock entities (change merge-stock-entity-alias-twins).

The same company may be registered as a bare code and a ``code#<id>`` alias.
Reads must resolve both to one entity view; writes must land on the bare code.
"""
from __future__ import annotations

from datetime import datetime, timezone

from fd_open_data_mcp.entities.aliases import (
    base_code,
    canonical_entity_id,
    sibling_entity_ids,
    sibling_entity_rows,
)
from fd_open_data_mcp.fetch.cache import (
    read_cache,
    read_cache_all,
    read_cache_range,
    write_cache,
)
from fd_open_data_mcp.models import Concept, Entity, SemanticObservation


def _stock(session, code: str, name: str | None = None) -> Entity:
    e = Entity(entity_type="stock", code=code, name_zh=name or code)
    session.add(e)
    session.commit()
    return e


def _concept(session) -> int:
    c = Concept(code="financials.revenue", entity_type="stock",
                frequency="yearly", unit="CNY", verified=True)
    session.add(c)
    session.commit()
    return c.id


def _obs(session, concept_id: int, entity_id: int, date: str, value: str,
         source: str = "akshare") -> None:
    session.add(SemanticObservation(
        concept_id=concept_id, entity_type="stock", entity_id=entity_id,
        date=date, granularity="year", value=value, unit="CNY",
        source_used=source, fetched_at=datetime.now(timezone.utc),
    ))
    session.commit()


def _twin(session):
    bare = _stock(session, "300502", "新易盛")
    alias = _stock(session, "300502#5409", "新易盛")
    return bare, alias


def test_base_code():
    assert base_code("300502#5409") == "300502"
    assert base_code("300502") == "300502"
    assert base_code(None) == ""


def test_sibling_ids_both_directions(session):
    bare, alias = _twin(session)
    assert set(sibling_entity_ids(session, "stock", bare.id)) == {bare.id, alias.id}
    assert set(sibling_entity_ids(session, "stock", alias.id)) == {bare.id, alias.id}


def test_no_twin_returns_self(session):
    lone = _stock(session, "600000")
    assert sibling_entity_ids(session, "stock", lone.id) == [lone.id]


def test_canonical_points_alias_to_bare(session):
    bare, alias = _twin(session)
    assert canonical_entity_id(session, "stock", alias.id) == bare.id
    assert canonical_entity_id(session, "stock", bare.id) == bare.id


def test_orphan_alias_stays_canonical(session):
    orphan = _stock(session, "000001#999")
    assert canonical_entity_id(session, "stock", orphan.id) == orphan.id


def test_read_bare_code_sees_alias_only_data(session):
    bare, alias = _twin(session)
    c = _concept(session)
    _obs(session, c, alias.id, "2025-12-31", "13")
    # No row on the bare entity: the alias side must resolve.
    obs = read_cache(session, c, "stock", bare.id, "2025-12-31", frequency="yearly")
    assert obs is not None
    assert obs.value == "13"


def test_read_all_sources_union(session):
    bare, alias = _twin(session)
    c = _concept(session)
    _obs(session, c, alias.id, "2025-12-31", "13")
    rows = read_cache_all(session, c, "stock", bare.id, "2025-12-31")
    assert [r.value for r in rows] == ["13"]


def test_read_all_sources_dedupes_same_point(session):
    """bare+alias holding the same (date, source) must not double-report."""
    bare, alias = _twin(session)
    c = _concept(session)
    _obs(session, c, alias.id, "2025-12-31", "13")
    _obs(session, c, bare.id, "2025-12-31", "13")
    rows = read_cache_all(session, c, "stock", bare.id, "2025-12-31")
    assert len(rows) == 1


def test_read_all_sources_keeps_differing_values(session):
    """Differing values on the same point must BOTH be visible (D rejection)."""
    bare, alias = _twin(session)
    c = _concept(session)
    _obs(session, c, alias.id, "2025-12-31", "14.6")
    _obs(session, c, bare.id, "2025-12-31", "14.63")
    rows = read_cache_all(session, c, "stock", bare.id, "2025-12-31")
    assert sorted(r.value for r in rows) == ["14.6", "14.63"]


def test_list_entities_hides_deprecated_alias(session):
    from fd_open_data_mcp.server import list_entities

    bare, alias = _twin(session)
    alias.metadata_json = {"deprecated": True}
    session.commit()
    rows = list_entities("stock")["rows"]
    ids = {r["id"] for r in rows}
    assert bare.id in ids and alias.id not in ids


def test_range_read_union(session):
    bare, alias = _twin(session)
    c = _concept(session)
    _obs(session, c, alias.id, "2024-12-31", "12")
    _obs(session, c, bare.id, "2025-12-31", "13")
    rows = read_cache_range(session, c, "stock", bare.id, "2024-01-01", "2025-12-31")
    assert sorted(r.value for r in rows) == ["12", "13"]


def test_write_alias_lands_on_bare(session):
    bare, alias = _twin(session)
    c = _concept(session)
    write_cache(session, c, "stock", alias.id, "2025-12-31", "13", "CNY", "akshare",
                granularity="year")
    stored = session.query(SemanticObservation).filter_by(concept_id=c, date="2025-12-31").all()
    assert [r.entity_id for r in stored] == [bare.id]


def test_sibling_rows_disclose_name_match(session):
    bare, alias = _twin(session)
    rows = sibling_entity_rows(session, "stock", bare.id, "新易盛")
    assert len(rows) == 1 and rows[0]["entity_id"] == alias.id
    assert rows[0]["name_matches"] is True
