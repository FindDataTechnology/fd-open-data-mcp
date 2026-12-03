"""Edge chain probe verdicts (unify-data-provider-plane 6.1)."""
from __future__ import annotations

from fd_open_data_mcp.models import Concept, Source
from fd_open_data_mcp.probe.edge_chain import classify, collect_evidence


def test_classify_four_states():
    assert classify({"db": "ok", "edge_sources": 0})[0] == 3
    assert classify({"db": "unreachable", "db_error": "x"})[0] == 2
    assert classify({"db": "ok", "edge_sources": 1, "row": None})[0] == 1
    assert classify({"db": "ok", "edge_sources": 1,
                     "row": {"value": "1", "source_used": "e"},
                     "provider": "e", "revoked_post_status": 401})[0] == 0


def test_probe_runs_the_whole_edge_chain(session):
    import fd_open_data_mcp.db as dbmod

    session.add(Concept(code="probe.gdp", entity_type="country", frequency="yearly",
                        unit="USD", verified=True))
    session.add(Source(name="edge-api", label="Edge", placement="edge"))
    session.commit()

    ev = collect_evidence(dbmod.get_database().get_session)
    code, note = classify(ev)
    assert code == 0, (ev, note)


def test_probe_says_not_electrified_without_edge_source(session):
    import fd_open_data_mcp.db as dbmod

    ev = collect_evidence(dbmod.get_database().get_session)
    assert classify(ev)[0] == 3


def test_probe_cannot_judge_when_db_unreachable():
    def boom():
        raise RuntimeError("down")

    ev = collect_evidence(boom)
    assert classify(ev)[0] == 2
