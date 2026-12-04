"""On-demand gap filling for price series (design D1/D2/D6, capability
``price-on-demand-fill``).

This is the orchestration layer over pieces that already existed:

- :func:`fetch.coverage.coverage` decides *what* is missing;
- ``dispatch._fetch_series_from`` does the actual upstream range call;
- :func:`fetch.cache.write_cache_range_new_only` adds only what is absent.

What it adds is the part nobody had: **a partially covered window used to come
back as if it were complete.** ``dispatch._read_range_one`` judges coverage by
staleness alone, so a window holding twelve cached days inside a two-year
request returned those twelve days with no indication that anything was absent.
For a price series that is silently wrong data — a backtest would compute a
return over twelve days and present it as a two-year result.

The fill is deliberately **additive**: only the missing intervals are fetched,
and a stored value is never overwritten. Both halves matter — fetching the whole
window would make cost proportional to the window instead of to the gap, and
overwriting would let today's forward-adjusted series rewrite the history an
existing run was computed from.

Failure is a labelled result, never an exception: a caller that asked for a fill
gets whatever is held plus ``gaps`` / ``fill_failed``, because partial data with
a stated gap is decidable while an exception loses the partial data entirely.
"""

from __future__ import annotations

import hashlib
import logging
from typing import Callable, Optional

from sqlalchemy.orm import Session

from fd_open_data_mcp.fetch import dispatch as _dispatch
from fd_open_data_mcp.provider_credentials import NeedsKeyBinding
from fd_open_data_mcp.fetch.cache import (
    _read_base_range,
    read_cache_range,
    write_cache_range_new_only,
)
from fd_open_data_mcp.fetch.coverage import coverage
from fd_open_data_mcp.models import Concept

logger = logging.getLogger(__name__)

#: Concepts eligible for gap filling. Price series are the motivating case: they
#: are dense, historical, and fetched by range. Filling a concept whose values
#: are revised (GDP revisions, restated financials) would pin an old value in
#: place forever, so the set is explicit rather than "anything".
FILLABLE_PREFIXES = ("price.",)


def is_fillable(concept: Concept | None) -> bool:
    """Whether this concept's gaps may be filled on demand."""
    if concept is None:
        return False
    return any(concept.code.startswith(p) for p in FILLABLE_PREFIXES)


def series_dates(
    session: Session, concept_id: int, entity_type: str, entity_id: int
) -> list[str]:
    """Every date this series has a point on (any source), date-ordered.

    This is the series' own trading calendar — the basis for judging coverage
    without an external calendar (design D1).

    Cost note (change: define-ingest-revision-and-coverage, decision 2C)
    --------------------------------------------------------------------
    This used to read EVERY row (all columns, all sources) just to collect dates:
    a 6,000-point series fetched 6,000 full rows to produce 6,000 strings. The
    narrowing below asks the database for ``DISTINCT date`` instead, which walks
    the existing ``uq_sem_obs`` index (concept, entity_type, entity_id, date, …)
    and never materializes a value column.

    Why a query rather than a materialized calendar table: a table would be
    derived state that can drift from the rows it summarizes (R3). A query is
    always correct for free. Decision 2C said "materialize"; measured against the
    actual query shape, the index-only form gets the win without the drift, so it
    is the one implemented. If it ever proves too slow on the production
    coordinator, adding the table is a local change confined to this function.
    """
    from sqlalchemy import distinct, select

    from fd_open_data_mcp.models import SemanticObservation

    stmt = (
        select(distinct(SemanticObservation.date))
        .where(
            SemanticObservation.concept_id == concept_id,
            SemanticObservation.entity_type == entity_type,
            SemanticObservation.entity_id == entity_id,
        )
        .order_by(SemanticObservation.date)
    )
    return [row[0] for row in session.execute(stmt) if row[0]]


def fingerprint(dates_values: list[tuple[str, object]]) -> str:
    """Content hash of one returned series (design D4).

    Derived from the (date, value) pairs actually returned, so it changes when
    the data changes and stays stable across identical reads. Callers record it
    to pin "the data this run saw"; it is deliberately not stored here, because
    the same stored rows yield different fingerprints under different windows.
    """
    h = hashlib.sha256()
    for date, value in sorted(dates_values):
        h.update(f"{date}={value}\n".encode())
    return h.hexdigest()


def fill_gaps(
    session: Session,
    concept_id: int,
    entity_type: str,
    entity_id: int,
    start: str,
    end: str,
    *,
    fetch_range: Optional[Callable[[str, str], dict]] = None,
    source: Optional[str] = None,
) -> dict:
    """Assess coverage, fetch the missing intervals, return the merged series.

    ``fetch_range(start, end) -> {date: value}`` performs one upstream range
    read; it defaults to the real dispatch path. Injecting it is what lets tests
    assert *which* intervals were requested — the property that separates "fills
    the gap" from "re-fetches everything".

    Returns a dict with ``points``, ``gaps`` (intervals still missing),
    ``fill_attempted``, ``fill_failed``, and ``fingerprint``.
    """
    concept = session.get(Concept, concept_id)
    if not is_fillable(concept):
        return {
            "points": [], "gaps": ((start, end),), "missing": [{"start": start, "end": end}],
            "market_closed": [], "fill_attempted": False,
            "fill_failed": False, "fingerprint": fingerprint([]),
            "note": "concept is not eligible for gap filling",
        }
    assert concept is not None

    dates = series_dates(session, concept_id, entity_type, entity_id)
    probed = _known_empty(session, concept_id, entity_type, entity_id)
    report = coverage(dates, start, end, known_empty=probed)
    # A cold series has no probed-empty record and its whole window is a gap, so
    # it must still be fetched: "nothing fetchable" here means either "complete"
    # or "everything left is already known to be absent".
    if report.complete or (not report.fetchable and report.gaps):
        merged = _read(session, concept_id, entity_type, entity_id, start, end)
        return _result(merged, report.gaps, False, False,
                       known_empty=report.known_empty)

    resolver = fetch_range or (
        lambda a, b: _fetch_interval(
            session, concept, entity_type, entity_id, a, b, source
        )
    )
    failed = False
    attempted = False
    errors: list[str] = []
    # Only intervals not already known to be empty. A market holiday looks
    # exactly like a hole to the coverage judgment, but asking again is a wasted
    # round trip: measured six per read on a two-year A-share window.
    for gap_start, gap_end in report.fetchable:
        attempted = True
        try:
            series, used_source = resolver(gap_start, gap_end)
        except Exception as exc:  # noqa: BLE001 - one bad interval must not kill the rest
            logger.warning(
                "gap fill failed for concept %s entity %s/%s [%s..%s]: %s",
                concept_id, entity_type, entity_id, gap_start, gap_end, exc,
            )
            failed = True
            errors.append(f"[{gap_start}..{gap_end}] {type(exc).__name__}: {exc}")
            continue
        if not series:
            # Distinguish "asked and there is nothing" from "could not ask".
            # A source that answered with an empty series proves the interval is
            # genuinely unpopulated (a market holiday) and is worth remembering;
            # a failure proves nothing and must stay retryable — conflating the
            # two would silently stop retrying a transient outage.
            if used_source:
                _record_empty(session, concept_id, entity_type, entity_id,
                              gap_start, gap_end)
            else:
                failed = True
                errors.append(f"[{gap_start}..{gap_end}] every source refused")
            continue
        # Additive only: a stored value survives even if upstream now differs.
        written = write_cache_range_new_only(
            session, concept_id, entity_type, entity_id, series,
            concept.unit, used_source,
        )
        if written < len(series):
            # A conflicting date, or one the retention window dropped. The rest
            # did land, but reporting success here would hide the hole.
            failed = True
            errors.append(
                f"[{gap_start}..{gap_end}] {written}/{len(series)} rows written"
            )

    # Re-assess rather than assume: a fill that partially succeeded leaves real
    # gaps, and reporting the ones that remain is the whole point.
    after = coverage(
        series_dates(session, concept_id, entity_type, entity_id), start, end,
        known_empty=_known_empty(session, concept_id, entity_type, entity_id),
    )
    merged = _read(session, concept_id, entity_type, entity_id, start, end)
    # Report every remaining gap: known-empty ones (the series does not trade
    # there) and unfetched ones alike, so a caller can always tell complete from
    # partial. Known-empty intervals are not a *failure*, which fill_failed says.
    return _result(merged, after.gaps, attempted, failed,
                   known_empty=after.known_empty, errors=errors)


def known_empty_intervals(
    session: Session, concept_id: int, entity_type: str, entity_id: int
) -> list[tuple[str, str]]:
    """Intervals already probed upstream and confirmed to hold no data.

    Public because callers that judge coverage for concepts this module refuses
    to *fill* still need the same "asked and there was nothing" record. Without
    it their coverage judgment cannot tell a holiday from a hole, and every
    window spanning a long holiday reads as missing.
    """
    from fd_open_data_mcp.models import PriceEmptyInterval

    rows = (
        session.query(PriceEmptyInterval)
        .filter_by(concept_id=concept_id, entity_type=entity_type,
                   entity_id=entity_id)
        .all()
    )
    return [(r.start, r.end) for r in rows]


def record_empty_interval(
    session: Session, concept_id: int, entity_type: str, entity_id: int,
    start: str, end: str,
) -> None:
    """Remember that upstream answered "no data" for this interval.

    Public counterpart of :func:`known_empty_intervals`; see that docstring for
    why a non-filling caller needs both.
    """
    _record_empty(session, concept_id, entity_type, entity_id, start, end)


def probe_interval(
    session: Session, concept: Concept, entity_type: str, entity_id: int,
    start: str, end: str, source: Optional[str] = None,
) -> tuple[dict, str]:
    """Ask upstream for one interval without writing anything.

    Returns ``(series, answered_source)``. An empty series with a non-empty
    source means "a source answered and there is nothing there" — the evidence
    a caller records as a market closure. An empty source means "nothing could
    be asked", which proves nothing and must stay retryable.
    """
    return _fetch_interval(session, concept, entity_type, entity_id, start, end, source)


def _known_empty(
    session: Session, concept_id: int, entity_type: str, entity_id: int
) -> list[tuple[str, str]]:
    return known_empty_intervals(session, concept_id, entity_type, entity_id)


def _record_empty(
    session: Session, concept_id: int, entity_type: str, entity_id: int,
    start: str, end: str,
) -> None:
    from sqlalchemy.exc import IntegrityError

    from fd_open_data_mcp.models import PriceEmptyInterval

    session.add(PriceEmptyInterval(
        concept_id=concept_id, entity_type=entity_type, entity_id=entity_id,
        start=start, end=end,
    ))
    try:
        session.commit()
    except IntegrityError:
        session.rollback()  # already recorded by a concurrent fill


def _fetch_interval(
    session: Session, concept: Concept, entity_type: str, entity_id: int,
    start: str, end: str, source: Optional[str] = None,
) -> tuple[dict, str]:
    """One upstream range call for one missing interval.

    Deliberately the same bricks ``dispatch._read_range_one`` uses — ranked
    sources, ``_build_range_params``, ``_extract_series`` — so a gap fill and a
    first fetch agree on what a range fetch means. It returns the source that
    answered as well as the series, because the rows must be written under that
    source's name: writing under a guessed source would create a second,
    parallel history for the same concept.

    The returned source is what tells the caller which of two empty outcomes
    happened, and the distinction is load-bearing:

    * ``({}, "")`` — no source could be asked (all threw, or none resolved an
      identifier). Proven nothing; the interval must stay retryable.
    * ``({}, "<source>")`` — a source answered and its series was empty. That is
      positive evidence the interval holds no data (a market holiday), which is
      what makes it recordable as ``known_empty`` and keeps the window from
      being re-probed on every read.

    Collapsing the second case into the first would make ``_record_empty`` dead
    code and leave every holiday indistinguishable from a hole — the read path
    used to do exactly that.
    """
    asked: Optional[str] = None
    for cand in _dispatch.rank_sources_for_concept(session, concept.id, None):
        cand_source = cand["source"]
        if source is not None and cand_source != source:
            continue
        identifier = _dispatch.resolve_identifier(
            session, entity_type, entity_id, cand_source
        )
        if identifier is None:
            continue
        for binding, fn in _dispatch._bindings_for_source(
            session, concept.id, cand_source
        ):
            params = _dispatch._build_range_params(fn, identifier, start, end, binding)
            # Same failover chain as dispatch_one: a function declaring
            # real_sources must be tried down its priority list before this
            # library source is given up. Without this, a banned primary real
            # source made the read path fall back while gap filling kept hitting
            # the dead one and failed the whole interval.
            real_sources = _dispatch._get_real_sources(fn)
            sources_to_try = real_sources if real_sources else [
                {"name": cand_source, "priority": 0}]
            for spec in sources_to_try:
                real_source = spec.get("name")
                try:
                    result = _dispatch.instrumented_fetch(
                        cand_source, fn.command, params,
                        real_source=real_source,
                        session=session, function_id=fn.id,
                        concept_id=concept.id, entity_type=entity_type,
                        entity_id=entity_id,
                        credential=fn.source.credential, caller_key=_dispatch._caller_key(),
                    )
                except NeedsKeyBinding:
                    # A missing caller key is not a source failure: fail over to
                    # another source would silently spend a shared key.
                    raise
                except Exception as exc:  # noqa: BLE001 - real_source failover
                    logger.warning(
                        "gap fill %s/%s failed for [%s..%s]: %s",
                        cand_source, real_source, start, end, exc,
                    )
                    continue
                # This real_source answered (it did not throw): from here on an
                # empty series is evidence of absence, not of failure.
                asked = cand_source
                series = _dispatch._extract_series(
                    result, binding.column.name, start, end, cand_source, fn.command,
                )
                if series:
                    return series, cand_source
    return {}, (asked or "")


def _read(
    session: Session, concept_id: int, entity_type: str, entity_id: int,
    start: str, end: str,
) -> list[dict]:
    rows = read_cache_range(session, concept_id, entity_type, entity_id, start, end)
    return [
        {"date": r.date, "value": _dispatch._coerce_value(r.value),
         "unit": r.unit, "source_used": r.source_used,
         "granularity": r.granularity}
        for r in rows
    ]


#: Markers that mean "the upstream refused us" rather than "our code broke"
#: (restore-astock-daily-freshness D-gapfill). Mirrors the executor's own list
#: (``scripts/bulk_ingest_astock_daily.RATE_LIMIT_MARKERS``) so the on-demand
#: path and the scheduled path agree on what an IP ban looks like; kept local
#: because this package must not import a script.
_REFUSAL_MARKERS = ("限流", "断开了连接", "RemoteDisconnected", "Connection aborted",
                    "timed out", "Timeout")


def _failure_reason(errors: list[str]) -> str:
    """One attributable cause for a fill that could not fetch (design D-gapfill).

    The spec's requirement is "distinguish upstream-refused from everything
    else, and keep a raw summary". A single boolean forced the operator to
    re-run to learn which — the 2026-11-09 eastmoney ban read identically to a
    local bug. With no per-interval errors the cause is genuinely unknown and
    says so instead of guessing.
    """
    if not errors:
        return "unknown"
    text = " ".join(errors)
    if any(m in text for m in _REFUSAL_MARKERS):
        return "upstream_refused"
    return "other"


def _result(
    points: list[dict], gaps, attempted: bool, failed: bool,
    known_empty=(), errors: Optional[list[str]] = None,
) -> dict:
    """Build the response, keeping the two kinds of absence distinguishable.

    ``gaps`` mixes two very different facts and a consumer cannot act correctly
    on the blend:

    * **market closed** — asked upstream and there is genuinely no data (a
      holiday). The series is complete for every day it trades.
    * **missing** — we do not have it and did not prove it absent. The series is
      partial, and any statistic computed over it is suspect.

    A backtest must reject the second and accept the first; reporting them as one
    list would force the consumer to either re-derive our trading calendar (a
    second implementation of the rules, which is exactly what this capability
    exists to prevent) or reject every window containing a holiday.
    """
    known = set(known_empty)
    pairs = [(p["date"], p["value"]) for p in points]
    return {
        "points": points,
        "gaps": [{"start": a, "end": b} for a, b in gaps],
        # The actionable subset: intervals not proven to be non-trading.
        "missing": [
            {"start": a, "end": b} for a, b in gaps if (a, b) not in known
        ],
        # Intervals proven to hold nothing upstream (market closed).
        "market_closed": [
            {"start": a, "end": b} for a, b in gaps if (a, b) in known
        ],
        "fill_attempted": attempted,
        "fill_failed": failed,
        # Only present on failure: a decidable cause plus a raw summary for the
        # operator (which interval, what the upstream said). Absent on success
        # so callers need no "ignore this on green" branch.
        **({"fill_failure_reason": _failure_reason(errors or []),
            "fill_error_summary": " | ".join(errors or [])[:1000]}
           if failed else {}),
        "fingerprint": fingerprint(pairs),
    }
