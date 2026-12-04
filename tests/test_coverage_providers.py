"""Source-view coverage matrix (provider-coverage-surface).

Negative arms the spec names:
- a source serving N concepts reports ``concepts == N`` and counts that match a
  per-concept reverse lookup of the concept inventory;
- a source serving nothing shows 0 (and no source row is invented);
- ``sole_source`` counts only concepts with a single bound source;
- an unreadable table raises ``CoverageNotMeasurable`` and the CLI exits
  non-zero instead of printing zeros.
"""
from __future__ import annotations

import datetime as dt

import pytest
from click.testing import CliRunner
from sqlalchemy.exc import OperationalError

from fd_open_data_protocol.schema import (
    ColumnSpec, ConceptHint, DatasourceManifest, FunctionSpec,
)

from fd_open_data_mcp.catalog.register import register_datasource
from fd_open_data_mcp.cli import cli
from fd_open_data_mcp.coverage import inventory
from fd_open_data_mcp.coverage.inventory import (
    CoverageNotMeasurable, coverage_inventory, provider_coverage,
)
from fd_open_data_mcp.models import Concept, SemanticObservation, Source, SourceRanking


def _manifest(name: str, codes: list[str]) -> DatasourceManifest:
    cols = [c.split(".")[-1] for c in codes]
    return DatasourceManifest(
        name=name, label=name,
        functions=[FunctionSpec(
            command="get_hist", frequency="daily", parameters=[],
            columns=[ColumnSpec(name=c, type="float", frequency="daily") for c in cols],
        )],
        concepts=[ConceptHint(column=c, concept=code, entity_type="stock",
                              unit="currency", frequency="daily")
                  for c, code in zip(cols, codes)],
    )


def _cid(session, code: str) -> int:
    return session.query(Concept).filter_by(code=code, entity_type="stock").one().id


def _obs(session, concept_id: int, date: str) -> None:
    session.add(SemanticObservation(
        concept_id=concept_id, entity_type="stock", entity_id=1, date=date,
        granularity="day", value="1.0", source_used="src-a",
    ))
    session.commit()


def _by_source(out: dict) -> dict[str, dict]:
    return {p["source"]: p for p in out["providers"]}


def test_source_counts_match_per_concept_lookup(session):
    # src-a serves two concepts, src-b (also) serves one of them.
    register_datasource(_manifest("src-a", ["price.close", "price.open"]), session)
    register_datasource(_manifest("src-b", ["price.close"]), session)
    close_id = _cid(session, "price.close")
    _obs(session, close_id, dt.date.today().isoformat())

    out = provider_coverage(session)
    prov = _by_source(out)

    assert prov["src-a"]["concepts"] == 2
    assert prov["src-b"]["concepts"] == 1
    assert out["total_sources"] == 2

    # Covered/stale must equal a per-concept reverse lookup of the inventory.
    rows = {r["concept_id"]: r for r in coverage_inventory(session)}
    for src, cids in {"src-a": {close_id, _cid(session, "price.open")},
                      "src-b": {close_id}}.items():
        assert prov[src]["covered"] == sum(1 for c in cids if rows[c]["ever_crawled"])
        assert prov[src]["stale"] == sum(1 for c in cids if rows[c]["stale"])
    assert prov["src-a"]["covered"] == 1


def test_rank_reflects_top_ranked_concepts(session):
    register_datasource(_manifest("src-a", ["price.close"]), session)
    register_datasource(_manifest("src-b", ["price.close"]), session)
    close_id = _cid(session, "price.close")

    for src, quality in (("src-a", 0.9), ("src-b", 0.4)):
        session.add(SourceRanking(source=src, concept_id=close_id,
                                  quality=quality, accessibility=1.0,
                                  freshness_fit=0.9))
    session.commit()

    prov = _by_source(provider_coverage(session))
    assert prov["src-a"]["rank"] == 1
    assert prov["src-b"]["rank"] == 0


def test_sole_source_and_empty_source(session):
    # close: two bound sources -> not sole. open: only src-a -> sole.
    register_datasource(_manifest("src-a", ["price.close", "price.open"]), session)
    register_datasource(_manifest("src-b", ["price.close"]), session)
    session.add(Source(name="empty-src", label="empty"))
    session.commit()

    prov = _by_source(provider_coverage(session))
    assert prov["src-a"]["sole_source"] == 1
    assert prov["src-b"]["sole_source"] == 0
    # A declared source serving nothing shows zeros; it is not omitted.
    assert prov["empty-src"]["concepts"] == 0
    assert prov["empty-src"]["covered"] == 0
    assert prov["empty-src"]["rank"] == 0


def test_not_measurable_raises_instead_of_zero(session, monkeypatch):
    def _boom(*a, **kw):
        raise OperationalError("SELECT 1", {}, Exception("table gone"))

    monkeypatch.setattr(inventory, "coverage_inventory", _boom)
    with pytest.raises(CoverageNotMeasurable):
        provider_coverage(session)


def test_cli_by_provider_exits_nonzero_when_not_measurable(session, monkeypatch):
    def _boom(*a, **kw):
        raise OperationalError("SELECT 1", {}, Exception("table gone"))

    monkeypatch.setattr(inventory, "coverage_inventory", _boom)
    result = CliRunner().invoke(cli, ["coverage", "--by-provider"])
    assert result.exit_code != 0
    assert "could not read" in result.output
