"""Uniform read envelope (change: uniform-data-read-envelope).

`read` / `read_series` return `provider` / `warnings[]` / `metadata` at the top
level, and every warning is derived from the actual read. The negative arms
here are the proof that it is not a hardcoded "looks fine" string: a mixed
read, a ranked fallback, an empty window, and a pinned source with no data
each produce their own code — while a clean top-ranked read produces none.
"""
from __future__ import annotations

import pytest

from fd_open_data_mcp.fetch.cache import write_cache
from fd_open_data_mcp.models import Concept, SourceRanking

T, E = "country", 42


@pytest.fixture
def concept(session):
    c = Concept(code="envelope_demo", entity_type=T, frequency="yearly",
                unit="USD", verified=True)
    session.add(c)
    session.commit()
    return c.id


def _rank(session, concept_id, *sources):
    for i, src in enumerate(sources):
        q = 1.0 - i / 10
        session.add(SourceRanking(source=src, concept_id=concept_id,
                                  quality=q, accessibility=q, freshness_fit=q))
    session.commit()


def _series(concept_id, start, end):
    from fd_open_data_mcp.server import read_series

    return read_series(concept_id, T, E, start=start, end=end)


def test_mixed_sources_name_every_provider(session, concept):
    write_cache(session, concept, T, E, "2020", "1", "USD", "worldbank")
    write_cache(session, concept, T, E, "2021", "2", "USD", "cnstats")

    out = _series(concept, "2020", "2021")

    assert out["provider"] == "mixed"
    assert out["providers"] == ["cnstats", "worldbank"]


def test_ranked_fallback_is_a_structured_warning(session, concept):
    _rank(session, concept, "worldbank", "cnstats")
    # Data exists only from the lower-ranked source.
    write_cache(session, concept, T, E, "2020", "1", "USD", "cnstats")

    out = _series(concept, "2020", "2020")

    assert out["provider"] == "cnstats"
    fallbacks = [w for w in out["warnings"] if w["code"] == "fell_back_from_ranked"]
    assert fallbacks == [{"code": "fell_back_from_ranked",
                          "preferred": "worldbank", "used": ["cnstats"]}]


def test_empty_window_is_its_own_code(session, concept):
    out = _series(concept, "2018", "2020")

    assert out["count"] == 0
    assert out["provider"] is None
    assert [w["code"] for w in out["warnings"]] == ["empty_window"]


def test_complete_top_ranked_read_carries_no_warnings(session, concept):
    """The mirror image: no false positives when nothing degraded."""
    _rank(session, concept, "worldbank")
    write_cache(session, concept, T, E, "2019", "1", "USD", "worldbank")
    write_cache(session, concept, T, E, "2020", "2", "USD", "worldbank")

    out = _series(concept, "2019", "2020")

    assert out["provider"] == "worldbank"
    assert out["warnings"] == []
    assert out["metadata"]["coverage_gaps"] == []
    assert out["metadata"]["as_of"]
    assert all(p["granularity"] for p in out["points"])


def test_read_pinned_to_a_source_with_no_data_warns(session, concept):
    from fd_open_data_mcp.server import read

    out = read(concept, T, E, ["2020"], source="not_a_source")

    assert out["provider"] is None
    assert {"code": "source_override_unknown", "source": "not_a_source"} in out["warnings"]


def test_read_wraps_rows_and_keeps_the_envelope_shape(session, concept):
    from fd_open_data_mcp.server import read

    write_cache(session, concept, T, E, "2020", "1", "USD", "worldbank")
    out = read(concept, T, E, ["2020"])

    assert out["provider"] == "worldbank"
    assert out["points"][0]["source_used"] == "worldbank"
    assert out["count"] == 1
    assert out["metadata"]["coverage_gaps"] == []
