"""A-tier owner-scoped trigger (crawl-control-plane 6.1)."""
from __future__ import annotations

import datetime as dt

from fd_open_data_mcp.models import CrawlSite, CrawlSource
from fd_open_data_mcp.platform_tools import trigger_platform_run

NOW = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)


def _seed(session, source="cn-stats", site="tencent"):
    session.add(CrawlSite(id=site, enabled=True))
    session.add(CrawlSource(source=source, site=site, schedule="0 6 * * *",
                            enabled=True, last_commit="c0ffee1"))
    session.commit()


def test_operator_unchanged(session):
    _seed(session)
    r = trigger_platform_run(session, "cn-stats", now=NOW)
    assert r["status"] == "triggered"


def test_non_operator_unauthorized_refused(session):
    _seed(session)
    r = trigger_platform_run(session, "cn-stats", now=NOW,
                             owner_kind="wire", owner_id="c42")
    assert r["status"] == "refused"
    assert "not authorized" in r["reason"]


def test_non_operator_authorized_triggered(session):
    _seed(session)
    r = trigger_platform_run(session, "cn-stats", now=NOW,
                             owner_kind="wire", owner_id="c42",
                             authorized_sources=["cn-stats"])
    assert r["status"] == "triggered"


def test_internal_owner_all_sources(session):
    _seed(session)
    r = trigger_platform_run(session, "cn-stats", now=NOW,
                             owner_kind="internal", owner_id="team-a")
    assert r["status"] == "triggered"
