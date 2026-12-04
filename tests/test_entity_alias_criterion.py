"""Red-green for the alias-twin criterion (rejection 2026-12-04).

The integrity digest must go RED when one observation is lost, and a missing
baseline must be red (never auto-written).
"""
from __future__ import annotations

import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fd_open_data_mcp.models import Concept, Entity, SemanticObservation

_SCRIPT = Path(__file__).parent.parent / "scripts" / "check_entity_alias_twins.py"


def _load():
    spec = importlib.util.spec_from_file_location("alias_criterion", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _seed(session):
    c = Concept(code="financials.revenue", entity_type="stock",
                frequency="yearly", unit="CNY", verified=True)
    bare = Entity(entity_type="stock", code="300502")
    alias = Entity(entity_type="stock", code="300502#5409")
    session.add_all([c, bare, alias])
    session.commit()
    session.add(SemanticObservation(
        concept_id=c.id, entity_type="stock", entity_id=alias.id, date="2025-12-31",
        granularity="year", value="13", unit="CNY", source_used="akshare",
        fetched_at=datetime.now(timezone.utc)))
    session.commit()
    return c.id, alias.id


def test_missing_baseline_is_red(session, tmp_path):
    mod = _load()
    _seed(session)
    result = mod.check(session, tmp_path / "missing.json", update=False)
    assert result["ok"] is False
    assert "baseline missing" in result["criterion_a"]["error"]
    assert not (tmp_path / "missing.json").exists()


def test_lost_observation_turns_digest_red(session, tmp_path):
    mod = _load()
    concept_id, alias_id = _seed(session)
    baseline = tmp_path / "baseline.json"
    green = mod.check(session, baseline, update=True)
    assert green["ok"] is True, green

    session.query(SemanticObservation).filter_by(
        concept_id=concept_id, entity_id=alias_id).delete()
    session.commit()
    red = mod.check(session, baseline, update=False)
    assert red["ok"] is False
    assert red["criterion_a"]["integrity_ok"] is False


def test_new_data_twin_grows_red(session, tmp_path):
    mod = _load()
    concept_id, _alias_id = _seed(session)
    baseline = tmp_path / "baseline.json"
    assert mod.check(session, baseline, update=True)["ok"] is True
    # A second twin appears -> data-bearing twin count grows past the baseline.
    bare2 = Entity(entity_type="stock", code="600000")
    alias2 = Entity(entity_type="stock", code="600000#9000")
    session.add_all([bare2, alias2])
    session.commit()
    session.add(SemanticObservation(
        concept_id=concept_id, entity_type="stock", entity_id=alias2.id,
        date="2025-12-31", granularity="year", value="1", unit="CNY",
        source_used="akshare", fetched_at=datetime.now(timezone.utc)))
    session.commit()
    red = mod.check(session, baseline, update=False)
    assert red["ok"] is False and red["criterion_b"]["grown"] is True


def test_shard_alias_rows_turn_probe_red(session, tmp_path):
    """E rejection: shard-only alias data must not leave the probe green."""
    from sqlalchemy import text

    mod = _load()
    _concept_id, alias_id = _seed(session)
    baseline = tmp_path / "baseline.json"
    assert mod.check(session, baseline, update=True)["ok"] is True

    session.execute(text(
        "CREATE TABLE ft_sem_obs_test (entity_id INTEGER, entity_type TEXT)"))
    session.execute(text(
        "INSERT INTO ft_sem_obs_test (entity_id, entity_type) VALUES (:a, 'stock')"),
        {"a": alias_id})
    session.commit()

    red = mod.check(session, baseline, update=False)
    assert red["ok"] is False
    assert red["shard_ok"] is False
    assert red["shard_alias_rows"]["ft_sem_obs_test"] == 1


def test_new_vintage_is_not_red(session, tmp_path):
    """Legitimate ingestion after the baseline must not look like data loss."""
    mod = _load()
    concept_id, _alias_id = _seed(session)
    baseline = tmp_path / "baseline.json"
    assert mod.check(session, baseline, update=True)["ok"] is True
    bare = session.query(Entity).filter_by(code="300502").one()
    session.add(SemanticObservation(
        concept_id=concept_id, entity_type="stock", entity_id=bare.id,
        date="2026-01-01", granularity="year", value="14", unit="CNY",
        source_used="akshare",
        fetched_at=datetime.now(timezone.utc) + timedelta(days=1)))
    session.commit()
    green = mod.check(session, baseline, update=False)
    assert green["ok"] is True
    assert green["criterion_a"]["integrity_ok"] is True
