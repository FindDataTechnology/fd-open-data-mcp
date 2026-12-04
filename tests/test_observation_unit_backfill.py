"""Historical NULL unit backfill（enforce-observation-unit-consistency 任务 2）。

判据：声明了单位的概念，其 NULL/空 unit 观测被补成声明值；未声明单位的概念保持
NULL（不臆造）；每批带 batch_id，可反向 restore；restore 后重跑同/新 batch 不撞主键。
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


backfill = _load("backfill_observation_units")

T = "stock"


def _seed(session):
    declared = Concept(code="price.close", entity_type=T, frequency="daily",
                       unit="currency_usd", verified=True)
    undeclared = Concept(code="ratio.pe", entity_type=T, frequency="daily",
                         unit=None, verified=True)
    session.add_all([declared, undeclared])
    session.commit()
    for c in (declared, undeclared):
        session.add(SemanticObservation(
            concept_id=c.id, entity_type=T, entity_id=1, date="2026-01-01",
            granularity="day", value="1", unit=None, source_used="http",
            obs_month="2026-01",
        ))
    session.commit()
    return declared.id, undeclared.id


def _units(session):
    return dict(session.execute(
        SemanticObservation.__table__.select().with_only_columns(
            SemanticObservation.__table__.c.concept_id,
            SemanticObservation.__table__.c.unit)
    ).all())


def test_backfill_fills_declared_leaves_undeclared(session):
    declared_id, undeclared_id = _seed(session)
    rc = backfill.run_backfill(session.get_bind(), "b1", dry=False)
    assert rc == 0
    session.commit()
    units = _units(session)
    assert units[declared_id] == "currency_usd"
    assert units[undeclared_id] is None, "未声明单位不得被臆造"


def test_restore_rolls_back_and_rerun_does_not_collide(session):
    declared_id, _ = _seed(session)
    engine = session.get_bind()
    assert backfill.run_backfill(engine, "b1", dry=False) == 0
    session.commit()
    assert _units(session)[declared_id] == "currency_usd"

    assert backfill.run_restore(engine, "b1") == 0
    session.commit()
    assert _units(session)[declared_id] is None, "restore 必须还原为 NULL"

    # 同一条观测再走一个新 batch：复合主键允许，id 单主键会撞。
    assert backfill.run_backfill(engine, "b2", dry=False) == 0
    session.commit()
    assert _units(session)[declared_id] == "currency_usd"
