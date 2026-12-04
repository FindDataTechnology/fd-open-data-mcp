"""Insert-only gap-fill writes (design D2).

The contract: gap filling adds missing dates and never rewrites a stored value.
That is what keeps a backtest reproducible — a forward-adjusted series is
rewritten wholesale upstream after every dividend, so a fill that "refreshed"
values would silently change the meaning of history under an existing run.

The assertions therefore check the stored value *after* an attempted overwrite,
not merely that a write happened.
"""

from __future__ import annotations

import pytest

from fd_open_data_mcp.errors import FinalizedObservationError
from fd_open_data_mcp.fetch.cache import (
    read_cache_range,
    write_cache_range,
    write_cache_range_new_only,
)
from fd_open_data_mcp.models import Concept

T, EID = "stock", 42
SRC = "akshare"
SRC_B = "polygon"


@pytest.fixture
def cid(session) -> int:
    """A real Concept row: observations carry a FK to it, so a bare id fails."""
    c = Concept(code="price.close", entity_type=T, frequency="daily",
                unit="currency", verified=True)
    session.add(c)
    session.commit()
    return c.id


def _stored(session, cid, start="2000-01-01", end="2099-12-31") -> dict[str, str]:
    return {r.date: r.value for r in read_cache_range(session, cid, T, EID, start, end)}


def test_existing_value_is_not_overwritten(session, cid) -> None:
    """The core guarantee: a fill must not change what is already stored."""
    write_cache_range(session, cid, T, EID, {"2026-01-05": 10.0}, "currency", SRC)
    changed = write_cache_range_new_only(
        session, cid, T, EID, {"2026-01-05": 12.0}, "currency", SRC
    )
    assert changed == 0, "nothing new was inserted"
    assert _stored(session, cid) == {"2026-01-05": "10.0"}, "the old value must survive"


def test_missing_dates_are_added_alongside_existing_ones(session, cid) -> None:
    write_cache_range(session, cid, T, EID, {"2026-01-05": 10.0}, "currency", SRC)
    inserted = write_cache_range_new_only(
        session, cid, T, EID,
        {"2026-01-05": 12.0, "2026-01-06": 11.0, "2026-01-07": 13.0},
        "currency", SRC,
    )
    assert inserted == 2, "only the two absent dates are new"
    assert _stored(session, cid) == {
        "2026-01-05": "10.0",  # untouched
        "2026-01-06": "11.0",
        "2026-01-07": "13.0",
    }


def test_second_fill_is_a_no_op(session, cid) -> None:
    """Idempotence is what makes repeated gap filling free."""
    rows = {"2026-01-05": 1.0, "2026-01-06": 2.0}
    assert write_cache_range_new_only(session, cid, T, EID, rows, "currency", SRC) == 2
    assert write_cache_range_new_only(session, cid, T, EID, rows, "currency", SRC) == 0
    assert _stored(session, cid) == {"2026-01-05": "1.0", "2026-01-06": "2.0"}


def test_empty_rows_touches_nothing(session, cid) -> None:
    assert write_cache_range_new_only(session, cid, T, EID, {}, "currency", SRC) == 0
    assert _stored(session, cid) == {}


def test_other_source_rows_are_untouched(session, cid) -> None:
    """Per-source coexistence: filling via one source must not clobber another."""
    write_cache_range(session, cid, T, EID, {"2026-01-05": 10.0}, "currency", SRC_B)
    write_cache_range_new_only(session, cid, T, EID, {"2026-01-05": 99.0}, "currency", SRC)
    stored = _stored(session, cid)
    assert stored["2026-01-05"] in {"10.0", "99.0"}  # both rows exist; read picks one
    from fd_open_data_mcp.fetch.cache import _read_base_range

    rows = _read_base_range(session, cid, T, EID, "2026-01-05", "2026-01-05")
    assert {r.source_used for r in rows} == {SRC, SRC_B}


def test_the_upsert_variant_still_refreshes(session, cid) -> None:
    """Contrast case: the first-fetch path *does* update —但已定型的点要带 reason。

    2026-11-10 起有定型写闸（make-observation-vintage-readable）：无理由覆写已定型
    观测会被拒。`write_cache_range` 的通路是**非空 revision_reason 即按 correction 放行**，
    所以这里带上 reason；不带 reason 必须被拒这条另有断言守着。
    """
    write_cache_range(session, cid, T, EID, {"2026-01-05": 10.0}, "currency", SRC)
    with pytest.raises(FinalizedObservationError):
        write_cache_range(session, cid, T, EID, {"2026-01-05": 12.0}, "currency", SRC)
    write_cache_range(session, cid, T, EID, {"2026-01-05": 12.0}, "currency", SRC,
                      revision_reason="上游修订旧值：分红前复权")
    assert _stored(session, cid) == {"2026-01-05": "12.0"}


def test_fill_after_upsert_keeps_the_refreshed_value(session, cid) -> None:
    write_cache_range(session, cid, T, EID, {"2026-01-05": 12.0}, "currency", SRC)
    write_cache_range_new_only(session, cid, T, EID, {"2026-01-05": 1.0}, "currency", SRC)
    assert _stored(session, cid) == {"2026-01-05": "12.0"}


@pytest.mark.parametrize("value", [0.0, -1.5, 1e9])
def test_numeric_edge_values_stored_as_strings(session, cid, value) -> None:
    write_cache_range_new_only(session, cid, T, EID, {"2026-02-02": value}, "currency", SRC)
    assert _stored(session, cid) == {"2026-02-02": str(value)}


# ---------------------------------------------------------------------------
# conflict isolation (fix-write-batch-conflict-isolation)
# ---------------------------------------------------------------------------


def test_one_conflict_does_not_discard_the_batch(session, cid, monkeypatch) -> None:
    """A unique-key collision on one date must not roll back the other dates."""
    import fd_open_data_mcp.fetch.cache as cache_mod
    from fd_open_data_mcp.models import SemanticObservation

    write_cache_range(session, cid, T, EID, {"2026-01-05": 10.0}, "currency", SRC)
    # Hide the committed row from the pre-write existence check: this is the
    # concurrent-writer shape, where the collision only surfaces at flush.
    monkeypatch.setattr(cache_mod, "_read_base_range", lambda *a, **k: [])

    written = write_cache_range_new_only(
        session, cid, T, EID,
        {"2026-01-05": 99.0, "2026-01-06": 11.0, "2026-01-07": 13.0},
        "currency", SRC,
    )
    assert written == 2, "the two non-conflicting dates must land"
    stored = {
        r.date: r.value
        for r in session.query(SemanticObservation).filter_by(
            concept_id=cid, entity_type=T, entity_id=EID, source_used=SRC,
        )
    }
    assert stored["2026-01-05"] == "10.0", "the existing value survives"
    assert stored["2026-01-06"] == "11.0"
    assert stored["2026-01-07"] == "13.0"


def test_conflict_does_not_rollback_other_pending_writes(session, cid, monkeypatch) -> None:
    """The failed row rolls back its own savepoint, not the caller's session."""
    import fd_open_data_mcp.fetch.cache as cache_mod
    from fd_open_data_mcp.models import SemanticObservation

    write_cache_range(session, cid, T, EID, {"2026-01-05": 10.0}, "currency", SRC)
    unrelated = SemanticObservation(
        concept_id=cid, entity_type=T, entity_id=EID + 1, date="2026-02-02",
        granularity="day", value="7.0", unit="currency", source_used=SRC,
    )
    session.add(unrelated)
    monkeypatch.setattr(cache_mod, "_read_base_range", lambda *a, **k: [])

    write_cache_range_new_only(
        session, cid, T, EID, {"2026-01-05": 99.0}, "currency", SRC
    )
    assert session.query(SemanticObservation).filter_by(
        concept_id=cid, entity_id=EID + 1, date="2026-02-02",
    ).first() is not None, "an unrelated pending write must not be rolled back"
