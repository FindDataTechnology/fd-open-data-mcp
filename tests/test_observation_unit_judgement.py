"""跨源单位一致性判据（enforce-observation-unit-consistency 负例③）。

真机缺陷形态：concept 403 `price.close`，polygon 源 `unit='currency_usd'`（6986 行）、
http 源 `unit=NULL`（138 行）。判据对这对 MUST 红；回填后 MUST 绿（不恒红）。

脚本在 `scripts/` 下不是包，故用 importlib 从路径加载函数。
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from fd_open_data_mcp.models import Concept, SemanticObservation

REPO = Path(__file__).resolve().parents[1]


def _load(name: str):
    path = REPO / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cross = _load("check_cross_source_unit_consistency")
single = _load("check_observation_unit_consistency")

T = "stock"


@pytest.fixture
def polygon_http_pair(session) -> int:
    """polygon=currency_usd / http=NULL 的那对（真机 403 price.close 形态）。"""
    c = Concept(code="price.close", entity_type=T, measure="close",
                unit="currency_usd", frequency="daily", verified=True)
    session.add(c)
    session.commit()
    for src, unit in (("polygon", "currency_usd"), ("http", None)):
        session.add(SemanticObservation(
            concept_id=c.id, entity_type=T, entity_id=1, date="2026-01-01",
            granularity="day", value="100", unit=unit, source_used=src,
            obs_month="2026-01",
        ))
    session.commit()
    return c.id


def test_cross_source_pair_is_red(session, polygon_http_pair):
    """负例③：polygon=currency_usd / http=NULL MUST 红。"""
    mismatches, _ = cross.find_cross_source_mismatches(session.connection())
    assert len(mismatches) == 1
    assert mismatches[0]["code"] == "price.close"
    units = {s["source"]: s["unit"] for s in mismatches[0]["sources"]}
    assert units == {"polygon": "currency_usd", "http": None}


def test_cross_source_pair_green_after_backfill(session, polygon_http_pair):
    """回填后判据 MUST 绿——证明它不恒红。"""
    from sqlalchemy import text
    session.execute(text("""
        UPDATE semantic_observations
        SET unit = 'currency_usd' WHERE unit IS NULL
    """))
    session.commit()
    mismatches, _ = cross.find_cross_source_mismatches(session.connection())
    assert mismatches == []


def test_single_source_null_is_red(session, polygon_http_pair):
    """单源 NULL 也是违例（30k+ 行缺陷的形态），不只在多源时才红。"""
    rows = single.find_mismatches(session.connection())
    assert ("price.close", "http", None, 1) in rows


def test_undeclared_concepts_are_reported_not_red(session):
    """概念未声明单位：登记，但不臆造（不产生 mismatch）。"""
    c = Concept(code="ratio.pe", entity_type=T, measure="pe",
                unit=None, frequency="daily", verified=True)
    session.add(c)
    session.commit()
    session.add(SemanticObservation(
        concept_id=c.id, entity_type=T, entity_id=1, date="2026-01-01",
        granularity="day", value="10", unit=None, source_used="polygon",
        obs_month="2026-01",
    ))
    session.commit()
    assert single.find_mismatches(session.connection()) == []
    assert single.undeclared_concepts(session.connection()) == ["ratio.pe"]
