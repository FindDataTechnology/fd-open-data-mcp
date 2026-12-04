"""Gap-fill orchestration (design D2/D6, capability price-on-demand-fill).

The property that matters is **which intervals get fetched**. A fill that
re-requested the whole window would look correct on a small fixture and cost a
full upstream round trip on every real request, so the fetcher is injected and
its calls are asserted — the tests fail if the covered middle is touched.

The second property is that a stored value survives a fill (see
``test_gap_fill_write.py``); here it is asserted end-to-end through ``fill_gaps``.
"""

from __future__ import annotations

import datetime as dt
from unittest.mock import MagicMock

import pytest

from fd_open_data_mcp.fetch.gapfill import fill_gaps, fingerprint, is_fillable
from fd_open_data_mcp.fetch.cache import write_cache_range
from fd_open_data_mcp.models import Concept

T, EID = "stock", 42
SRC = "akshare"


@pytest.fixture
def cid(session) -> int:
    c = Concept(code="price.close", entity_type=T, frequency="daily",
                unit="currency", verified=True)
    session.add(c)
    session.commit()
    return c.id


@pytest.fixture
def other_cid(session) -> int:
    c = Concept(code="financials.revenue", entity_type=T, frequency="quarterly",
                unit="CNY", verified=True)
    session.add(c)
    session.commit()
    return c.id


def _weekdays(a: str, b: str) -> list[str]:
    out, d = [], dt.date.fromisoformat(a)
    while d <= dt.date.fromisoformat(b):
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += dt.timedelta(days=1)
    return out


class Recorder:
    """Injectable fetcher: records every interval it is asked for."""

    def __init__(self, values: dict[str, float] | None = None) -> None:
        self.calls: list[tuple[str, str]] = []
        self._values = values

    def __call__(self, start: str, end: str):
        self.calls.append((start, end))
        if self._values is None:
            return {}, ""
        return {d: v for d, v in self._values.items() if start <= d <= end}, SRC


# ---------------------------------------------------------------------------
# eligibility
# ---------------------------------------------------------------------------


def test_price_concept_is_fillable(session, cid) -> None:
    assert is_fillable(session.get(Concept, cid))


def test_non_price_concept_is_not_filled(session, other_cid) -> None:
    """Revised-value concepts must not be pinned in place by an additive fill."""
    out = fill_gaps(session, other_cid, T, EID, "2026-01-01", "2026-06-30")
    assert out["fill_attempted"] is False
    assert out["note"]


# ---------------------------------------------------------------------------
# only the missing intervals are fetched
# ---------------------------------------------------------------------------


def test_covered_middle_is_never_refetched(session, cid) -> None:
    """The headline property: cost is proportional to the gap, not the window."""
    covered = _weekdays("2026-01-01", "2026-06-30")
    write_cache_range(
        session, cid, T, EID, {d: 10.0 for d in covered}, "currency", SRC
    )
    rec = Recorder({d: 1.0 for d in _weekdays("2025-01-01", "2026-10-17")})
    out = fill_gaps(
        session, cid, T, EID, "2025-01-01", "2026-10-17", fetch_range=rec
    )
    assert rec.calls, "the missing stretches must be fetched"
    # No requested interval may overlap the already-covered middle.
    for start, end in rec.calls:
        assert end < "2026-01-01" or start > "2026-06-30", (
            f"interval {start}..{end} re-fetches covered data"
        )
    assert out["gaps"] == []


def test_cold_series_fetches_the_whole_window_once(session, cid) -> None:
    rec = Recorder({d: 1.0 for d in _weekdays("2025-01-01", "2026-10-17")})
    out = fill_gaps(
        session, cid, T, EID, "2025-01-01", "2026-10-17", fetch_range=rec
    )
    assert len(rec.calls) == 1, "a cold series needs exactly one range fetch"
    assert rec.calls[0] == ("2025-01-01", "2026-10-17")


def test_complete_window_fetches_nothing(session, cid) -> None:
    covered = _weekdays("2026-01-01", "2026-06-30")
    write_cache_range(
        session, cid, T, EID, {d: 10.0 for d in covered}, "currency", SRC
    )
    rec = Recorder({})
    out = fill_gaps(
        session, cid, T, EID, "2026-01-01", "2026-06-30", fetch_range=rec
    )
    assert rec.calls == [], "a complete window must not hit the network"
    assert out["fill_attempted"] is False
    assert out["gaps"] == []


# ---------------------------------------------------------------------------
# additive: a stored value survives
# ---------------------------------------------------------------------------


def test_fill_does_not_rewrite_an_existing_point(session, cid) -> None:
    write_cache_range(session, cid, T, EID, {"2026-01-05": 10.0}, "currency", SRC)
    rec = Recorder({"2026-01-05": 99.0, "2026-01-06": 11.0})
    out = fill_gaps(
        session, cid, T, EID, "2026-01-01", "2026-01-10", fetch_range=rec
    )
    by_date = {p["date"]: p["value"] for p in out["points"]}
    assert by_date["2026-01-05"] == 10.0, "the stored value must survive"
    assert by_date["2026-01-06"] == 11.0, "the missing day is added"


# ---------------------------------------------------------------------------
# failure degrades with a labelled gap (design D6)
# ---------------------------------------------------------------------------


def test_upstream_failure_still_returns_held_points(session, cid) -> None:
    covered = _weekdays("2026-01-01", "2026-03-31")
    write_cache_range(
        session, cid, T, EID, {d: 10.0 for d in covered}, "currency", SRC
    )
    out = fill_gaps(
        session, cid, T, EID, "2025-01-01", "2026-10-17", fetch_range=Recorder(None)
    )
    assert out["points"], "held data is still returned"
    assert out["fill_attempted"] is True
    assert out["fill_failed"] is True
    assert out["gaps"], "the missing stretches must be named, not implied"


def test_cold_series_with_failing_upstream_reports_the_whole_window(session, cid) -> None:
    out = fill_gaps(
        session, cid, T, EID, "2025-01-01", "2026-10-17", fetch_range=Recorder(None)
    )
    assert out["points"] == []
    assert out["fill_failed"] is True
    assert out["gaps"][0]["start"] == "2025-01-01"


def test_one_bad_interval_does_not_stop_the_others(session, cid) -> None:
    """A partial fill is still worth returning.

    A cold series yields one interval, so this starts from a *mid-covered*
    series to get a leading and a trailing interval — then only one of them is
    made to fail, which is the case the isolation guarantee is about.
    """
    covered = _weekdays("2026-01-01", "2026-06-30")
    write_cache_range(
        session, cid, T, EID, {d: 10.0 for d in covered}, "currency", SRC
    )

    def flaky(start, end):
        # The leading stretch fails; the trailing one succeeds.
        if start < "2026-01-01":
            return {}, ""
        return {d: 1.0 for d in _weekdays(start, end)}, SRC

    out = fill_gaps(
        session, cid, T, EID, "2025-01-01", "2026-10-17", fetch_range=flaky
    )
    assert out["fill_failed"] is True, "the failing stretch must be reported"
    assert len(out["gaps"]) == 1 and out["gaps"][0]["end"] < "2026-01-01", (
        f"only the failed stretch should remain: {out['gaps']}"
    )
    # The covered middle plus the successfully filled tail are both returned.
    dates = {p["date"] for p in out["points"]}
    assert "2026-03-02" in dates, "held data is returned"
    assert any(d > "2026-06-30" for d in dates), "the filled tail is returned"


# ---------------------------------------------------------------------------
# fingerprint (design D4)
# ---------------------------------------------------------------------------


def test_fingerprint_is_stable_across_identical_reads(session, cid) -> None:
    covered = _weekdays("2026-01-01", "2026-06-30")
    write_cache_range(
        session, cid, T, EID, {d: 10.0 for d in covered}, "currency", SRC
    )
    first = fill_gaps(session, cid, T, EID, "2026-01-01", "2026-06-30")
    second = fill_gaps(session, cid, T, EID, "2026-01-01", "2026-06-30")
    assert first["fingerprint"] == second["fingerprint"]


def test_fingerprint_changes_when_a_gap_is_filled(session, cid) -> None:
    write_cache_range(session, cid, T, EID, {"2026-01-05": 10.0}, "currency", SRC)
    before = fill_gaps(session, cid, T, EID, "2026-01-01", "2026-01-10")
    after = fill_gaps(
        session, cid, T, EID, "2026-01-01", "2026-01-10",
        fetch_range=Recorder({"2026-01-06": 11.0}),
    )
    assert before["fingerprint"] != after["fingerprint"]


def test_fingerprint_is_content_sensitive() -> None:
    a = fingerprint([("2026-01-01", 1.0), ("2026-01-02", 2.0)])
    b = fingerprint([("2026-01-01", 1.0), ("2026-01-02", 2.5)])
    c = fingerprint([("2026-01-01", 1.0)])
    assert a != b and a != c
    # Order of input must not matter.
    assert a == fingerprint([("2026-01-02", 2.0), ("2026-01-01", 1.0)])
    assert fingerprint([]) == fingerprint([])


# ---------------------------------------------------------------------------
# reverse self-check (task 3.4)
# ---------------------------------------------------------------------------


def test_reverse_selfcheck_a_broken_gate_is_caught(session, cid, monkeypatch) -> None:
    """Prove the degrade assertions can fail.

    A test suite passes trivially if the thing it guards cannot break. Here the
    coverage judgment is stubbed to report "no gaps" — the silent-wrong-data bug
    this capability exists to fix — and the result must visibly disagree with
    what the caller needs: while ``fill_failed`` is set, ``gaps`` claims
    completeness. The real assertions (above) fail on exactly this shape.
    """
    import fd_open_data_mcp.fetch.gapfill as gapfill_mod

    from fd_open_data_mcp.fetch.coverage import Coverage

    monkeypatch.setattr(
        gapfill_mod,
        "coverage",
        lambda dates, start, end, **kw: Coverage(
            span_start="2026-01-01", span_end="2026-06-30",
            present=(), gaps=(),
        ),
    )
    out = fill_gaps(
        session, cid, T, EID, "2025-01-01", "2026-10-17",
        fetch_range=Recorder(None),
    )
    # With "no gaps" reported, no fetch is attempted and nothing is filled — so
    # a series that is actually empty comes back claiming to be complete. That
    # is precisely the silent-wrong-data bug, and it is what the real tests
    # above catch: they assert points were returned *and* gaps were named.
    assert out["fill_attempted"] is False
    assert out["gaps"] == []
    assert out["points"] == [], "the broken gate serves an empty window as complete"


# ---------------------------------------------------------------------------
# probed-empty intervals: ask once, not every read
# ---------------------------------------------------------------------------


def test_an_interval_that_answers_empty_is_asked_only_once(session, cid) -> None:
    """A market holiday looks like a hole; it must not be re-asked on every read.

    Measured on a two-year A-share window: six such intervals, so an
    unconditional retry meant six wasted upstream calls per read.
    """
    covered = _weekdays("2026-01-01", "2026-06-30")
    write_cache_range(
        session, cid, T, EID, {d: 10.0 for d in covered}, "currency", SRC
    )
    calls: list[tuple[str, str]] = []

    def answers_empty(start, end):
        calls.append((start, end))
        return {}, SRC  # a source answered: genuinely no data here

    fill_gaps(session, cid, T, EID, "2025-01-01", "2026-10-17",
              fetch_range=answers_empty)
    first_round = len(calls)
    fill_gaps(session, cid, T, EID, "2025-01-01", "2026-10-17",
              fetch_range=answers_empty)
    assert len(calls) == first_round, (
        f"asked {len(calls) - first_round} extra times for intervals already "
        "known to hold nothing"
    )


def test_a_failed_interval_stays_retryable(session, cid) -> None:
    """Conflating 'no data' with 'could not ask' would hide a transient outage."""
    covered = _weekdays("2026-01-01", "2026-06-30")
    write_cache_range(
        session, cid, T, EID, {d: 10.0 for d in covered}, "currency", SRC
    )
    for _ in range(2):
        out = fill_gaps(
            session, cid, T, EID, "2025-01-01", "2026-10-17",
            fetch_range=Recorder(None),
        )
        assert out["fill_failed"] is True, "a failure stays a failure"
        assert out["gaps"], "and the interval is still reported as missing"


# ---------------------------------------------------------------------------
# a failed fill says *why* (restore-astock-daily-freshness D-gapfill)
# ---------------------------------------------------------------------------


def _cache_mid(session, cid) -> None:
    covered = _weekdays("2026-01-01", "2026-06-30")
    write_cache_range(
        session, cid, T, EID, {d: 10.0 for d in covered}, "currency", SRC
    )


def test_upstream_refusal_is_named_as_such(session, cid) -> None:
    """All providers refused (the 2026-11-09 eastmoney-ban shape): the reason
    must say "upstream refused", not a bare boolean."""
    _cache_mid(session, cid)

    def rate_limited(start, end):
        raise RuntimeError("RemoteDisconnected('Remote end closed connection')")

    out = fill_gaps(
        session, cid, T, EID, "2025-01-01", "2026-10-17", fetch_range=rate_limited,
    )
    assert out["fill_failed"] is True
    assert out["fill_failure_reason"] == "upstream_refused"
    assert "RemoteDisconnected" in out["fill_error_summary"], (
        "a raw summary must survive for the operator")


def test_a_local_bug_is_not_reported_as_an_upstream_refusal(session, cid) -> None:
    """The opposite arm: a local exception (e.g. a serialization bug) must NOT
    read as "upstream refused" — the two have opposite remedies."""
    _cache_mid(session, cid)

    def broken(start, end):
        raise ValueError("cannot serialize Decimal to JSON")

    out = fill_gaps(
        session, cid, T, EID, "2025-01-01", "2026-10-17", fetch_range=broken,
    )
    assert out["fill_failed"] is True
    assert out["fill_failure_reason"] == "other"
    assert "cannot serialize" in out["fill_error_summary"]


def test_a_successful_fill_carries_no_failure_reason(session, cid) -> None:
    out = fill_gaps(
        session, cid, T, EID, "2025-01-01", "2026-10-17",
        fetch_range=Recorder({d: 1.0 for d in _weekdays("2025-01-01", "2026-10-17")}),
    )
    assert out["fill_failed"] is False
    assert "fill_failure_reason" not in out


# ---------------------------------------------------------------------------
# the real fetch path (``_fetch_interval``): answered-empty vs could-not-ask
# ---------------------------------------------------------------------------


def test_fetch_interval_reports_the_source_that_answered_empty(
    session, cid, monkeypatch
) -> None:
    """The distinction that makes ``known_empty`` reachable at all.

    ``fill_gaps`` only records a probed-empty interval when the fetcher names a
    source ("answered and there was nothing"). The real fetcher used to return
    ``({}, "")`` for that case too, so a market holiday was indistinguishable
    from an outage and ``_record_empty`` never ran — the ``known_empty`` table
    stayed empty and every holiday read as a missing interval. Every other test
    in this file injects its own fetcher, which is exactly why that went
    unnoticed; this one drives the real one.
    """
    from fd_open_data_mcp.fetch import dispatch as dispatch_mod
    from fd_open_data_mcp.fetch import gapfill as gapfill_mod

    monkeypatch.setattr(
        dispatch_mod, "rank_sources_for_concept",
        lambda *a, **kw: [{"source": SRC}],
    )
    monkeypatch.setattr(
        dispatch_mod, "resolve_identifier", lambda *a, **kw: "IDENT",
    )
    binding, fn = MagicMock(name="binding"), MagicMock(name="fn")
    fn.command = "cmd"
    monkeypatch.setattr(
        dispatch_mod, "_bindings_for_source",
        lambda *a, **kw: [(binding, fn)],
    )
    # An instrumented fetch that succeeds and yields an empty series — the
    # signature of a holiday, not of a failure.
    monkeypatch.setattr(
        dispatch_mod, "instrumented_fetch", lambda *a, **kw: {"data": []},
    )
    monkeypatch.setattr(
        dispatch_mod, "_extract_series", lambda *a, **kw: {},
    )

    concept = session.get(Concept, cid)
    series, used = gapfill_mod._fetch_interval(
        session, concept, T, EID, "2026-10-01", "2026-10-07",
    )
    assert series == {}
    assert used == SRC, (
        "an answered-but-empty interval must name its source, otherwise the "
        "caller cannot tell a holiday from an outage and never records it"
    )


def test_fetch_interval_reports_no_source_when_every_attempt_throws(
    session, cid, monkeypatch
) -> None:
    """A failed ask must stay retryable: no source name, no ``known_empty``."""
    from fd_open_data_mcp.fetch import dispatch as dispatch_mod
    from fd_open_data_mcp.fetch import gapfill as gapfill_mod

    monkeypatch.setattr(
        dispatch_mod, "rank_sources_for_concept",
        lambda *a, **kw: [{"source": SRC}],
    )
    monkeypatch.setattr(
        dispatch_mod, "resolve_identifier", lambda *a, **kw: "IDENT",
    )
    binding, fn = MagicMock(name="binding"), MagicMock(name="fn")
    fn.command = "cmd"
    monkeypatch.setattr(
        dispatch_mod, "_bindings_for_source",
        lambda *a, **kw: [(binding, fn)],
    )

    def _boom(*a, **kw):
        raise dispatch_mod.FetchError("down")

    monkeypatch.setattr(dispatch_mod, "instrumented_fetch", _boom)

    concept = session.get(Concept, cid)
    series, used = gapfill_mod._fetch_interval(
        session, concept, T, EID, "2026-10-01", "2026-10-07",
    )
    assert series == {}
    assert used == "", "a failure proves nothing and must not be recorded as empty"


def test_holiday_is_recorded_and_a_recovers(session, cid, monkeypatch) -> None:
    """End to end: a holiday answered empty is recorded, then read as closed.

    The window spans a holiday with data on both sides; after the fill the
    interval must appear in ``market_closed`` rather than ``missing``, which is
    what lets the backtest gate accept a window containing it.
    """
    before = _weekdays("2026-09-28", "2026-09-30")
    after = _weekdays("2026-10-08", "2026-10-09")
    write_cache_range(
        session, cid, T, EID, {d: 10.0 for d in before + after}, "currency", SRC
    )

    def answers_empty(start, end):
        return {}, SRC  # a source answered: genuinely no data here

    out = fill_gaps(session, cid, T, EID, "2026-09-28", "2026-10-09",
                    fetch_range=answers_empty)
    closed = [(i["start"], i["end"]) for i in out["market_closed"]]
    assert closed, f"the holiday must be reported as closed, got {out['gaps']}"
    assert out["missing"] == [], (
        f"a proven-empty holiday must not stay in missing: {out['missing']}"
    )


def test_fetch_interval_threads_credential_and_caller_key(session, cid, monkeypatch):
    """The BYOK bound key must reach the runner. gapfill used to call
    instrumented_fetch without credential/caller_key, so a credential=user
    provider silently fell back to the shared hub key."""
    from fd_open_data_mcp.fetch import dispatch as dispatch_mod
    from fd_open_data_mcp.fetch import gapfill as gapfill_mod

    monkeypatch.setattr(
        dispatch_mod, "rank_sources_for_concept",
        lambda *a, **kw: [{"source": SRC}],
    )
    monkeypatch.setattr(dispatch_mod, "resolve_identifier", lambda *a, **kw: "IDENT")
    binding, fn = MagicMock(name="binding"), MagicMock(name="fn")
    fn.command = "cmd"
    fn.source.credential = "user"
    monkeypatch.setattr(
        dispatch_mod, "_bindings_for_source",
        lambda *a, **kw: [(binding, fn)],
    )
    monkeypatch.setattr(dispatch_mod, "_caller_key", lambda: "caller-a")
    seen: dict = {}

    def _capture(*a, **kw):
        seen.update(kw)
        return {"data": []}

    monkeypatch.setattr(dispatch_mod, "instrumented_fetch", _capture)
    monkeypatch.setattr(dispatch_mod, "_extract_series", lambda *a, **kw: {})

    concept = session.get(Concept, cid)
    gapfill_mod._fetch_interval(session, concept, T, EID, "2026-10-01", "2026-10-07")
    assert seen.get("credential") == "user"
    assert seen.get("caller_key") == "caller-a"


# ---------------------------------------------------------------------------
# real_source failover (fix-gapfill-real-source-failover)
# ---------------------------------------------------------------------------


def _fake_dispatch(monkeypatch, *, real_sources, succeed_on):
    """Stub ranked dispatch so only the real_source loop is under test.

    ``succeed_on`` names the real_source whose call returns data; every other
    call (including a call with no real_source, as the old code made) raises.
    Pass a collection to accept several labels (the no-real_sources case may be
    called with None or the library source name and behaves identically).
    """
    from fd_open_data_mcp.fetch import dispatch as dispatch_mod

    ok = succeed_on if isinstance(succeed_on, (set, tuple, list)) else {succeed_on}
    monkeypatch.setattr(
        dispatch_mod, "rank_sources_for_concept",
        lambda *a, **kw: [{"source": SRC}],
    )
    monkeypatch.setattr(dispatch_mod, "resolve_identifier", lambda *a, **kw: "IDENT")
    binding, fn = MagicMock(name="binding"), MagicMock(name="fn")
    fn.command = "cmd"
    fn.parameters = []
    fn.real_sources = real_sources
    fn.source.credential = None
    monkeypatch.setattr(
        dispatch_mod, "_bindings_for_source", lambda *a, **kw: [(binding, fn)],
    )
    monkeypatch.setattr(dispatch_mod, "_caller_key", lambda: None)
    calls: list = []

    def fake(source, command, params, **kw):
        calls.append(kw.get("real_source"))
        if kw.get("real_source") not in ok:
            raise RuntimeError(f"{kw.get('real_source')} refused")
        return {"data": [1]}

    monkeypatch.setattr(dispatch_mod, "instrumented_fetch", fake)
    monkeypatch.setattr(
        dispatch_mod, "_extract_series",
        lambda *a, **kw: {"2026-01-05": 10.0},
    )
    return calls


def test_gap_fill_fails_over_to_secondary_real_source(session, cid, monkeypatch) -> None:
    calls = _fake_dispatch(
        monkeypatch,
        real_sources=[{"name": "eastmoney", "priority": 0},
                      {"name": "tencent", "priority": 1}],
        succeed_on="tencent",
    )
    out = fill_gaps(session, cid, T, EID, "2026-01-05", "2026-01-05")
    assert calls == ["eastmoney", "tencent"], "primary then secondary, in order"
    assert out["fill_failed"] is False
    assert {p["date"]: p["value"] for p in out["points"]}["2026-01-05"] == 10.0


def test_gap_fill_reports_failure_when_every_real_source_refuses(session, cid, monkeypatch) -> None:
    _fake_dispatch(
        monkeypatch,
        real_sources=[{"name": "eastmoney", "priority": 0},
                      {"name": "tencent", "priority": 1}],
        succeed_on="never",
    )
    out = fill_gaps(session, cid, T, EID, "2026-01-05", "2026-01-05")
    assert out["fill_failed"] is True
    assert out["points"] == []


def test_gap_fill_without_real_sources_is_unchanged(session, cid, monkeypatch) -> None:
    calls = _fake_dispatch(monkeypatch, real_sources=None,
                           succeed_on={None, SRC})
    out = fill_gaps(session, cid, T, EID, "2026-01-05", "2026-01-05")
    assert len(calls) == 1 and calls[0] in (None, SRC), (
        "no declared real_source -> one fetch, no failover chain"
    )
    assert out["fill_failed"] is False


# ---------------------------------------------------------------------------
# write-result consumption (fix-write-batch-conflict-isolation)
# ---------------------------------------------------------------------------


def test_gap_fill_marks_partial_write_failed(session, cid, monkeypatch) -> None:
    """A series whose dates did not all land must not report success."""
    from fd_open_data_mcp.fetch import cache as cache_mod

    covered = _weekdays("2026-01-01", "2026-01-06")
    write_cache_range(
        session, cid, T, EID, {d: 10.0 for d in covered}, "currency", SRC
    )
    # Hide the committed rows from the pre-write existence check (the
    # concurrent-writer shape), so the refetched covered date collides.
    monkeypatch.setattr(cache_mod, "_read_base_range", lambda *a, **k: [])

    class OverlappingFetcher:
        """A range call that also returns the already-covered date."""

        def __call__(self, start, end):
            return ({"2026-01-06": 2.0, "2026-01-07": 1.0,
                     "2026-01-08": 1.0, "2026-01-09": 1.0}, SRC)

    out = fill_gaps(
        session, cid, T, EID, "2026-01-01", "2026-01-12",
        fetch_range=OverlappingFetcher(),
    )
    assert out["fill_failed"] is True
    by_date = {p["date"]: p["value"] for p in out["points"]}
    assert by_date["2026-01-06"] == 10.0, "the stored value must survive"
    assert by_date["2026-01-07"] == 1.0, "the non-conflicting dates must still land"
