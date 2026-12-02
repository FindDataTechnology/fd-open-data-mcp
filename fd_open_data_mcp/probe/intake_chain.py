"""Self-serve crawl intake chain probe (self-serve-crawl-intake 10.2).

Chain: submit CrawlTask -> target safety gate -> persist ``crawl_tasks`` ->
read back owner-scoped. Verdict is taken from the row re-read from the DB in a
fresh session (upstream native), not from the submit call's return value.

Exit codes (chain-electrification, four states that never masquerade):
  0 ok               submit + readback + owner isolation + safety block match
  1 violation        chain electrified but a hop disagrees with the ledger
  2 cannot-judge     DB/schema unreadable (MUST NOT be read as pass)
  3 not-electrified  no real (non-probe) crawl_tasks rows exist yet

The probe is read-mostly: it submits two rows (one benign, one metadata target)
and deletes them again. It never fetches the target, so it makes no network
call and costs nothing.

Usage:
    FD_OPEN_DATA_MCP_DATABASE_URL=postgresql+psycopg://... \\
        python -m fd_open_data_mcp.probe.intake_chain
"""
from __future__ import annotations

import json
import sys

PROBE_LABEL = "chain-probe:self-serve-crawl-intake"
PROBE_LABEL_PREFIX = "chain-probe:"
OWNER_KIND = "internal"
OWNER_ID = "chain-probe"
OTHER_OWNER_ID = "chain-probe-other"
BENIGN_TARGET = "https://example.com/self-serve-crawl-probe"
METADATA_TARGET = "http://169.254.169.254/latest/meta-data/"


def classify(ev: dict) -> tuple[int, str]:
    """Pure four-state verdict over collected evidence (unit-testable)."""
    if ev.get("db") != "ok":
        return 2, f"cannot-judge: {ev.get('db_error') or 'database unreadable'}"
    if not ev.get("history_rows"):
        return 3, "not-electrified: no real non-probe crawl_tasks rows exist"

    sub = ev.get("submitted") or {}
    if not sub.get("id"):
        return 1, "violation: submitted task not readable back from crawl_tasks"
    if sub.get("destination") != f"team:{OWNER_ID}" or sub.get("payer") != "none":
        return 1, (f"violation: custody drift destination={sub.get('destination')!r} "
                   f"payer={sub.get('payer')!r}")
    if ev.get("cross_owner_visible"):
        return 1, "violation: cross-owner read leaked the task"

    blocked = ev.get("blocked") or {}
    if blocked.get("status") != "blocked":
        return 1, f"violation: metadata target not blocked (status={blocked.get('status')!r})"
    if not str(blocked.get("reason") or "").startswith("ssrf"):
        return 1, f"violation: safety reason not a structured ssrf reason: {blocked.get('reason')!r}"

    return 0, (f"ok: task {sub['id']} persisted + owner-scoped; "
               f"metadata target blocked ({blocked['reason']})")


def collect_evidence(session_factory) -> dict:
    """Drive a real intake hop against the DB. Returns a JSON-able evidence dict."""
    from sqlalchemy import or_

    from fd_open_data_mcp.intake import get_crawl_task, list_crawl_tasks, submit_crawl_task
    from fd_open_data_mcp.models import CrawlTask

    ev: dict = {"db": "ok", "history_rows": 0}
    ids: list[int] = []
    try:
        reader = session_factory()
        try:
            ev["history_rows"] = (reader.query(CrawlTask)
                                  .filter(or_(CrawlTask.label.is_(None),
                                              ~CrawlTask.label.like(PROBE_LABEL_PREFIX + "%")))
                                  .count())
        finally:
            reader.close()

        writer = session_factory()
        try:
            snap = submit_crawl_task(
                writer, owner_kind=OWNER_KIND, owner_id=OWNER_ID,
                target_spec={"url_template": BENIGN_TARGET}, label=PROBE_LABEL)
            writer.commit()
            ids.append(snap["id"])
            blk = submit_crawl_task(
                writer, owner_kind=OWNER_KIND, owner_id=OWNER_ID,
                target_spec={"url_template": METADATA_TARGET}, label=PROBE_LABEL)
            writer.commit()
            ids.append(blk["id"])
        finally:
            writer.close()

        # Re-read in a fresh session: the verdict is the stored row, not the return value.
        reader = session_factory()
        try:
            rows = list_crawl_tasks(reader, owner_kind=OWNER_KIND, owner_id=OWNER_ID)
            ev["submitted"] = next((r for r in rows if r["id"] == ids[0]), None)
            ev["blocked"] = next((r for r in rows if r["id"] == ids[1]), None)
            ev["cross_owner_visible"] = get_crawl_task(
                reader, owner_kind=OWNER_KIND, owner_id=OTHER_OWNER_ID,
                task_id=ids[0]) is not None
        finally:
            reader.close()
    except Exception as exc:  # noqa: BLE001 - unreadable ledger => cannot-judge
        ev = {"db": "unreachable", "db_error": f"{type(exc).__name__}: {exc}"}
    finally:
        try:
            cleaner = session_factory()
            try:
                cleaner.query(CrawlTask).filter(CrawlTask.label == PROBE_LABEL).delete()
                cleaner.commit()
            finally:
                cleaner.close()
        except Exception:  # noqa: BLE001 - cleanup must not mask the verdict
            pass
    return ev


def main(argv: list[str]) -> int:
    from fd_open_data_mcp.db import get_database

    db = get_database()
    evidence = collect_evidence(db.get_session)
    rc, verdict = classify(evidence)
    print(json.dumps({"verdict": verdict, "evidence": evidence},
                     ensure_ascii=False, indent=2, default=str))
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
