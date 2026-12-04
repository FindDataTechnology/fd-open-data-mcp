"""Unified observation reads: shard-complete, ranking-aware, granularity-carrying.

Negative arms for `unify-observation-read-modes`. Each asserts a fact the OLD
read implementation got wrong (silently), reproduced on prod sha-40e4fb6:

1. ``source=`` / ``all_sources`` must see rows that live only on a shard FT
   (astock_daily on xinru3) — old code queried the base table only → false [].
2. the default read must select the source_rankings winner even when that
   source's row is only on a shard — old code never saw it.
3. a same-day mixed-granularity series must expose ``granularity`` per point —
   old server.py points had no such field, so quarter and ytd_h1 looked alike.

SQLite has no FDW, so the shard foreign tables are simulated as same-shaped
tables named ``ft_sem_obs_<shard>`` (the convention the PG catalog discovery
uses); the union read must find them the same way it finds real foreign tables.
"""
from __future__ import annotations

from sqlalchemy import text

from fd_open_data_mcp.fetch.cache import read_cache_all, read_cache_range, write_cache
from fd_open_data_mcp.models import Concept, SourceRanking

T, E = "stock", 60
SHARD = "ft_sem_obs_xinru3"

_COLS = ("concept_id", "entity_type", "entity_id", "date", "granularity",
         "value", "unit", "source_used", "fetched_at")


def _concept(session, frequency="daily", code="price.close"):
    c = Concept(code=code, entity_type=T, frequency=frequency, unit="CNY")
    session.add(c)
    session.commit()
    return c.id


def _shard_table(session, name=SHARD):
    """A same-shaped table standing in for the FDW-backed shard relation."""
    session.execute(text(
        f"CREATE TABLE {name} AS SELECT * FROM semantic_observations WHERE 0"
    ))
    session.commit()


def _insert_shard(session, concept_id, date, value, source_used,
                  granularity="day", name=SHARD, unit="CNY"):
    session.execute(text(
        f"INSERT INTO {name} ({', '.join(_COLS)}) VALUES "
        f"(:c, :t, :e, :d, :g, :v, :u, :s, CURRENT_TIMESTAMP)"
    ), {"c": concept_id, "t": T, "e": E, "d": date, "g": granularity,
        "v": value, "u": unit, "s": source_used})
    session.commit()


def _rank(session, concept_id, source, quality):
    session.add(SourceRanking(source=source, concept_id=concept_id, quality=quality,
                              accessibility=0.5, freshness_fit=0.5))
    session.commit()


# --- arm 1: shard-pinned read hits the shard row -------------------------------


def test_source_pinned_read_hits_shard_row(session):
    c = _concept(session)
    _shard_table(session)
    _insert_shard(session, c, "2006-07-17", "12.5", "astock_daily")

    pinned = read_cache_range(session, c, T, E, "2006-07-01", "2006-07-31",
                              source="astock_daily")
    assert [r.value for r in pinned] == ["12.5"], (
        "source-pinned read must see the shard-only row (old code returned [])")

    all_rows = read_cache_all(session, c, T, E, "2006-07-17")
    assert [r.source_used for r in all_rows] == ["astock_daily"], (
        "all_sources must include shard rows (old code returned [])")


def test_dispatch_all_sources_does_not_deny_shard_coverage(session):
    from fd_open_data_mcp.fetch import dispatch as dispatch_mod

    c = _concept(session)
    _shard_table(session)
    _insert_shard(session, c, "2006-07-17", "12.5", "astock_daily")

    out = dispatch_mod.read(session, c, T, E, ["2006-07-17"], all_sources=True)
    got = out[0]
    assert got["source_used"] == "astock_daily"
    assert got.get("error") != "no source holds a value", (
        "a shard-hosted row must not be reported as 'no source holds a value'")


# --- arm 2: source_rankings decides the default read ---------------------------


def test_default_read_picks_ranked_source_even_on_shard(session):
    c = _concept(session)
    _shard_table(session)
    # polygon (preferred) is only on the shard; http on the base table.
    _insert_shard(session, c, "2024-01-02", "38229843.7", "polygon")
    write_cache(session, c, T, E, "2024-01-02", "38229800", "CNY", "http")
    _rank(session, c, "polygon", 0.9)
    _rank(session, c, "http", 0.5)

    rows = read_cache_range(session, c, T, E, "2024-01-01", "2024-12-31")
    assert [r.source_used for r in rows] == ["polygon"], (
        "default read must serve the source_rankings winner (old code served http)")
    assert rows[0].value == "38229843.7"

    # ranking churn takes effect on the next read, no rewrite
    session.query(SourceRanking).filter_by(source="http", concept_id=c)\
        .update({"quality": 0.95})
    session.commit()
    rows = read_cache_range(session, c, T, E, "2024-01-01", "2024-12-31")
    assert [r.source_used for r in rows] == ["http"]


# --- arm 3: mixed-granularity points stay distinguishable ----------------------


def test_series_points_carry_granularity(session):
    from fd_open_data_mcp import server as srv

    c = _concept(session, frequency="quarterly", code="gdp.q")
    write_cache(session, c, T, E, "2026-06-30", "15.62", "CNY", "polygon",
                granularity="quarter")
    write_cache(session, c, T, E, "2026-06-30", "34.63", "CNY", "polygon",
                granularity="ytd_h1")

    out = srv.read_series(c, T, E, start="2026-01-01", end="2026-12-31")
    points = out["points"]
    assert len(points) == 2, points
    assert {p["granularity"] for p in points} == {"quarter", "ytd_h1"}, (
        "same-day points of different granularity must be distinguishable "
        f"(old code omitted granularity): {points}")


# --- arm 4 (reverse): plain single-source point is unchanged ------------------


def test_single_source_point_read_unchanged(session):
    c = _concept(session)
    write_cache(session, c, T, E, "2024-01-02", "10.0", "CNY", "astock_daily")

    rows = read_cache_range(session, c, T, E, "2024-01-01", "2024-12-31")
    assert [(r.date, r.value, r.source_used) for r in rows] == [
        ("2024-01-02", "10.0", "astock_daily")]
