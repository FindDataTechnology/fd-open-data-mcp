"""Unified six-tool surface: contract + real DB behavior (SQLite fixtures)."""
from __future__ import annotations

import pytest

from fd_open_data_mcp.models import Concept, Entity, SemanticObservation
from fd_open_data_mcp.server import (
    capabilities, coverage, discover, get, read, unified_list,
)


def _seed(session):
    c = Concept(code="NY.GDP.MKTP.CD", name_en="GDP", name_zh="国内生产总值",
                category="macro", entity_type="country", unit="USD",
                frequency="year", verified=True, deprecated=False)
    other = Concept(code="SP.POP.TOTL", name_en="Population", name_zh="人口",
                    category="macro", entity_type="country", unit="persons",
                    frequency="year", verified=True, deprecated=False)
    e = Entity(entity_type="country", code="CN", name_en="China", name_zh="中国")
    session.add_all([c, other, e])
    session.flush()
    session.add(SemanticObservation(
        concept_id=c.id, entity_type="country", entity_id=e.id,
        date="2023-12-31", granularity="year", value="126000000000000",
        unit="USD", source_used="worldbank",
    ))
    session.commit()
    return c, other, e


def test_capabilities_lists_eight_tools_and_kinds():
    out = capabilities()
    assert out["surface"] == "unified-data-mcp/v2"
    assert out["read_tools"] == ["capabilities", "discover", "list", "get", "read", "coverage"]
    assert out["cloud_crawl_tools"] == ["crawl_request", "crawl_request_status"]
    assert out["tools"] == out["read_tools"] + out["cloud_crawl_tools"]
    names = {k["kind"] for k in out["kinds"]}
    assert {"concept", "entity", "observation", "registry_entry", "relationship",
            "hotel", "hotel_kpi", "restaurant", "flower"} <= names


def test_list_and_get_concept_entity(session):
    c, other, e = _seed(session)
    listed = unified_list("concept", {"query": "GDP", "limit": 10})
    assert listed["count"] == 1 and listed["items"][0]["code"] == "NY.GDP.MKTP.CD"
    got = get("concept", {"concept_id": c.id})
    assert got["item"]["code"] == c.code
    got_by_code = get("concept", {"code": other.code})
    assert got_by_code["item"]["id"] == other.id
    ent = unified_list("entity", {"entity_type": "country"})
    assert ent["count"] == 1 and ent["items"][0]["code"] == "CN"
    got_e = get("entity", {"entity_type": "country", "code": "CN"})
    assert got_e["item"]["name_zh"] == "中国"


def test_read_observation_accepts_unified_and_legacy_forms(session):
    c, _other, e = _seed(session)
    out = read(kind="observation",
               identity={"concept_id": c.id, "entity_type": "country", "entity_id": e.id},
               filters={"start": "2023-01-01", "end": "2023-12-31"})
    assert out["count"] == 1 and float(out["points"][0]["value"]) == 126000000000000.0
    legacy = read(concept_id=c.id, entity_type="country", entity_id=e.id,
                  dates=["2023-12-31"], all_sources=True)
    assert legacy["count"] == 1


def test_list_observation_and_coverage(session):
    c, _other, e = _seed(session)
    obs = unified_list("observation", {"concept_id": c.id})
    assert obs["count"] == 1 and obs["items"][0]["latest_date"] == "2023-12-31"
    cov = coverage(kind="observation",
                   identity={"concept_id": c.id, "entity_type": "country", "entity_id": e.id})
    assert cov["coverage"]["row_count"] == 1 and cov["coverage"]["covered"] is True
    agg = coverage()
    assert "total_concepts" in agg and "stores" in agg


def test_list_unknown_kind_and_filter_are_structured_errors(session):
    assert unified_list("no_such_kind")["error"] == "unknown_kind"
    assert unified_list("concept", {"bogus": 1})["error"] == "unknown_filter"


def test_discover_returns_matches_and_legacy_fields(monkeypatch):
    monkeypatch.setattr(
        "fd_open_data_mcp.server.ai_search",
        lambda **kwargs: {"query": kwargs["query"], "concepts": [
            {"id": 7, "code": "NY.GDP.MKTP.CD", "name_en": "GDP"}
        ], "entities": [], "values": []},
    )
    out = discover("gdp")
    assert out["matches"] == [{"id": 7, "code": "NY.GDP.MKTP.CD", "name_en": "GDP",
                               "kind": "concept", "identity": {"concept_id": 7}}]
    assert out["concepts"][0]["id"] == 7

def test_migration_contract_marks_only_open_data_tools_retired():
    from fd_open_data_mcp.tool_migrations import retired_tool_names

    retired = retired_tool_names()
    assert "read" not in retired["fd-open-data-mcp"]  # same name extended, not retired
    assert "read_series" in retired["fd-open-data-mcp"]
    assert "ai_search" in retired["fd-open-data-mcp"]
    # 独立文档/业务 server 继续在线：其工具名不算撤下旧名
    assert retired["fd-cn-report"] == []
    assert retired["fd-find-data-business-mcp"] == ["law_read", "law_search", "legal_docs_read", "legal_docs_search"]
    assert retired["market-public"] == []
