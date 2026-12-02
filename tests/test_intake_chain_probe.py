"""Hermetic four-state tests for the self-serve crawl intake chain probe (10.2).

The verdict must be derived from the row re-read from the DB, never from the
submit call's return value; a fresh sqlite DB proves the round-trip.
"""
from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from fd_open_data_mcp.models import Base, CrawlTask
from fd_open_data_mcp.probe import intake_chain as probe

GOOD = {
    "db": "ok", "history_rows": 3,
    "submitted": {"id": 1, "destination": "team:chain-probe", "payer": "none"},
    "cross_owner_visible": False,
    "blocked": {"status": "blocked", "reason": "ssrf:metadata"},
}


def _factory(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'probe.db'}",
                           connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


def test_classify_ok():
    assert probe.classify(GOOD)[0] == 0


def test_classify_not_electrified():
    ev = dict(GOOD, history_rows=0)
    assert probe.classify(ev)[0] == 3


def test_classify_cannot_judge():
    assert probe.classify({"db": "unreachable", "db_error": "down"})[0] == 2


def test_classify_violations_are_exit_1():
    assert probe.classify(dict(GOOD, submitted=None))[0] == 1
    assert probe.classify(dict(GOOD, cross_owner_visible=True))[0] == 1
    assert probe.classify(dict(GOOD, blocked={"status": "submitted"}))[0] == 1
    assert probe.classify(dict(GOOD, blocked={"status": "blocked", "reason": "x"}))[0] == 1
    assert probe.classify(
        dict(GOOD, submitted={"id": 1, "destination": "team:other", "payer": "none"}))[0] == 1


def test_collect_roundtrip_uses_stored_row(tmp_path):
    factory = _factory(tmp_path)
    seed = factory()
    seed.add(CrawlTask(owner_kind="internal", owner_id="team-real",
                       target_spec={"url_template": "https://real.example"},
                       destination="team:team-real", payer="none", status="submitted"))
    seed.commit()
    seed.close()

    ev = probe.collect_evidence(factory)
    rc, verdict = probe.classify(ev)
    assert rc == 0, verdict
    assert ev["history_rows"] == 1
    assert ev["submitted"]["destination"] == "team:chain-probe"
    assert ev["blocked"]["reason"].startswith("ssrf")
    assert ev["cross_owner_visible"] is False

    chk = factory()
    try:
        assert chk.query(CrawlTask).count() == 1  # probe rows cleaned up
    finally:
        chk.close()


def test_collect_empty_db_is_not_electrified(tmp_path):
    factory = _factory(tmp_path)
    ev = probe.collect_evidence(factory)
    assert probe.classify(ev)[0] == 3
    chk = factory()
    try:
        assert chk.query(CrawlTask).count() == 0
    finally:
        chk.close()
