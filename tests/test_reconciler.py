"""Reconciler tests (add-fund-crawl-control-center, spec crawl-control-center).

Covers: due-policy selection (cron + timezone), per-policy single-flight,
date-range builder (since_last/trailing/explicit), plan-size guardrail with
force override, launcher abstraction, the completion probe, and the failed-
close error diagnosis (2026-10-05 incident: empty error_head on early crash).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fd_open_data_protocol.schema import (
    ColumnSpec, ConceptHint, DatasourceManifest, FunctionSpec,
)
from sqlalchemy import text

from fd_open_data_mcp.catalog.register import register_datasource
from fd_open_data_mcp.models import CrawlPolicy, PolicyRun, Schedule
from fd_open_data_mcp.refresh import reconciler
from fd_open_data_mcp.refresh.reconciler import (
    build_date_range, estimate_fetches, reconcile_once,
)

NOW = datetime(2025, 6, 15, 12, 0, tzinfo=timezone.utc)


def _register(session) -> int:
    register_datasource(DatasourceManifest(
        name="test-src", label="Test Src",
        functions=[FunctionSpec(
            command="get_hist", frequency="daily", parameters=[],
            columns=[ColumnSpec(name="close", type="float", frequency="daily")],
        )],
        concepts=[ConceptHint(column="close", concept="price.close",
                              entity_type="stock", unit="currency", frequency="daily")],
    ), session)
    from fd_open_data_mcp.models import Concept
    return session.query(Concept).filter_by(code="price.close", entity_type="stock").first().id


def _policy(session, cid, **over) -> CrawlPolicy:
    kw = dict(
        name="p1", enabled=True, concept_ids=[cid], entity_type="stock",
        entity_ids=[1, 2], date_policy={"mode": "explicit", "start": "2025-06-01"},
        frequency="daily", mode="per_date", cron_expr="0 * * * *", timezone="UTC",
        last_run_at=NOW - timedelta(hours=2),   # hourly cron -> due at NOW
    )
    kw.update(over)
    p = CrawlPolicy(**kw)
    session.add(p)
    session.commit()
    return p


class _FakeLauncher:
    def __init__(self, poll_state="unknown", diagnose_result=None):
        self.launched: list[tuple] = []
        self.poll_state = poll_state
        self.diagnose_result = diagnose_result
        self.diagnosed: list[str] = []

    def launch(self, plan, policy):
        self.launched.append((plan, policy))
        # Launcher Protocol returns (job_ref, cluster_id); None = no cluster
        # (scrapyd/legacy single-cluster path).
        return (f"job-{len(self.launched)}", None)

    def poll(self, job_ref):
        return self.poll_state

    def diagnose(self, job_ref):
        # K8s launchers expose pod terminal-state evidence on the failed close
        # path (2026-10-05 incident); None = pod already reclaimed.
        self.diagnosed.append(job_ref)
        return self.diagnose_result


# ─── due selection + single-flight (5.1) ─────────────────────────────────────
def test_due_policy_launches_and_records_run(session):
    cid = _register(session)
    p = _policy(session, cid)
    launcher = _FakeLauncher()
    summary = reconcile_once(session, launcher, now=NOW)
    assert [l["policy"] for l in summary["launched"]] == ["p1"]
    run = session.query(PolicyRun).filter_by(policy_id=p.id).one()
    assert run.status == "running"
    assert run.job_ref == "job-1"
    assert run.plan_json["wanted_concepts"][0]["concept_id"] == cid
    # SQLite strips tzinfo; compare in UTC
    assert p.last_run_at.replace(tzinfo=timezone.utc) == NOW


def test_not_due_policy_is_skipped(session):
    cid = _register(session)
    # hourly cron fired at 12:00 exactly -> next fire 13:00 > NOW
    _policy(session, cid, last_run_at=NOW)
    launcher = _FakeLauncher()
    summary = reconcile_once(session, launcher, now=NOW)
    assert summary["launched"] == [] and launcher.launched == []


def test_disabled_policy_is_skipped(session):
    cid = _register(session)
    _policy(session, cid, enabled=False)
    launcher = _FakeLauncher()
    assert reconcile_once(session, launcher, now=NOW)["launched"] == []


def test_single_flight_blocks_overlap(session):
    cid = _register(session)
    p = _policy(session, cid)
    session.add(PolicyRun(policy_id=p.id, status="running", job_ref="old-job",
                          started_at=NOW - timedelta(hours=1)))
    session.commit()
    launcher = _FakeLauncher()  # poll returns "unknown" -> old run stays open
    summary = reconcile_once(session, launcher, now=NOW)
    assert summary["launched"] == []
    assert summary["skipped"][0]["policy"] == "p1"
    assert "single-flight" in summary["skipped"][0]["reason"]


def test_completion_probe_closes_finished_runs(session):
    cid = _register(session)
    p = _policy(session, cid, cron_expr="0 0 1 1 *")  # yearly, not due
    run = PolicyRun(policy_id=p.id, status="running", job_ref="done-job",
                    started_at=NOW - timedelta(hours=3))
    session.add(run)
    session.commit()
    launcher = _FakeLauncher(poll_state="success")
    summary = reconcile_once(session, launcher, now=NOW)
    assert summary["probed_closed"] == 1
    # fix-silent-zero-yield-crawls D3: a succeeded job that never reported
    # yield counters closes zero_yield — exit code 0 no longer means "success"
    assert run.status == "zero_yield"
    assert run.finished_at.replace(tzinfo=timezone.utc) == NOW

    # ...and one that DID report counters closes on its yield
    ok = PolicyRun(policy_id=p.id, status="running", job_ref="done-job-2",
                   started_at=NOW - timedelta(hours=3),
                   plan_cells=10, rows_attempted=10, rows_new=4)
    session.add(ok)
    session.commit()
    summary = reconcile_once(session, _FakeLauncher(poll_state="success"), now=NOW)
    assert summary["probed_closed"] == 1
    assert ok.status == "success"


# ─── failed-close error diagnosis (2026-10-05 incident) ──────────────────────
def test_failed_job_without_checkin_synthesizes_error_detail(session):
    """Job failed + no runner yield report -> a non-empty summary carrying the
    pod's exit code / log tail lands on policy_runs.detail AND, through the
    close mirror, on crawl_runs.error_head (which was empty in the incident)."""
    from fd_open_data_mcp.models import CrawlRun

    cid = _register(session)
    p = _policy(session, cid, cron_expr="0 0 1 1 *",  # yearly: probe only, no relaunch
                source_filter=["test-src"])
    run = PolicyRun(policy_id=p.id, status="running", job_ref="crawl-policy-1-x",
                    started_at=NOW - timedelta(hours=3))
    session.add(run)
    session.commit()
    diag = ("job crawl-policy-1-x failed before the runner checked in; "
            "pod scraw/crawl-policy-1-x-abcde container=crawler exitCode=1 "
            'reason=Error message="ModuleNotFoundError: No module named scrapy"')
    launcher = _FakeLauncher(poll_state="failed", diagnose_result=diag)
    summary = reconcile_once(session, launcher, now=NOW)
    assert summary["probed_closed"] == 1
    assert run.status == "failed"
    assert launcher.diagnosed == ["crawl-policy-1-x"]
    assert run.detail and "exitCode=1" in run.detail
    assert "ModuleNotFoundError" in run.detail
    row = session.query(CrawlRun).filter_by(source="test-src", kind="concept").one()
    assert row.status == "failed"
    assert row.error_head and "exitCode=1" in row.error_head


def test_runner_reported_failed_run_not_overwritten(session):
    """A runner that checked in (counters present) is never re-synthesized:
    diagnose is not even attempted and a pre-existing detail stays untouched."""
    from fd_open_data_mcp.models import CrawlRun

    cid = _register(session)
    p = _policy(session, cid, cron_expr="0 0 1 1 *", source_filter=["test-src"])
    run = PolicyRun(policy_id=p.id, status="running", job_ref="crawl-policy-1-y",
                    started_at=NOW - timedelta(hours=3),
                    rows_attempted=42, rows_new=17)
    session.add(run)
    session.commit()
    launcher = _FakeLauncher(poll_state="failed",
                             diagnose_result="POD EVIDENCE MUST NOT APPEAR")
    summary = reconcile_once(session, launcher, now=NOW)
    assert summary["probed_closed"] == 1
    assert run.status == "failed"
    assert run.detail is None                    # nothing synthesized
    assert launcher.diagnosed == []              # diagnosis not even attempted
    row = session.query(CrawlRun).filter_by(source="test-src", kind="concept").one()
    assert not row.error_head


def test_reclaimed_pod_falls_back_to_nonempty_note(session):
    """diagnose finds nothing (pod TTL-collected) -> a terse non-empty note
    with the job name, so a failed close never carries an empty summary."""
    cid = _register(session)
    p = _policy(session, cid, cron_expr="0 0 1 1 *")
    run = PolicyRun(policy_id=p.id, status="running", job_ref="crawl-policy-9-gone",
                    started_at=NOW - timedelta(hours=3))
    session.add(run)
    session.commit()
    reconcile_once(session, _FakeLauncher(poll_state="failed", diagnose_result=None),
                   now=NOW)
    assert run.status == "failed"
    assert run.detail and "crawl-policy-9-gone" in run.detail
    assert "pod 已回收" in run.detail


# ─── the Job object outlives the pod (2026-11-17) ────────────────────────────
# Live evidence these two fixtures come from: on 2026-11-17 both failed Jobs had
# 0 pods (pod-gc had reaped them) while their own status.conditions still named
# two DIFFERENT causes. The reconciler read only the pods, so policy_runs.detail
# said the same "pod 已回收，无终态可抓" for both — which crawl-run-telemetry
# forbids ("该合成 SHALL NOT 因 pod 随后被回收而失效").

_BACKOFF_JOB = {
    "spec": {"activeDeadlineSeconds": 10800},
    "status": {"conditions": [
        {"type": "FailureTarget", "status": "True",
         "reason": "BackoffLimitExceeded",
         "message": "Job has reached the specified backoff limit"},
        {"type": "Failed", "status": "True",
         "reason": "BackoffLimitExceeded",
         "message": "Job has reached the specified backoff limit"},
    ]},
}
_DEADLINE_JOB = {
    "spec": {"activeDeadlineSeconds": 10800},
    "status": {"conditions": [
        {"type": "FailureTarget", "status": "True",
         "reason": "DeadlineExceeded",
         "message": "Job was active longer than specified deadline"},
        {"type": "Failed", "status": "True",
         "reason": "DeadlineExceeded",
         "message": "Job was active longer than specified deadline"},
    ]},
}


def test_job_conditions_survive_pod_reclamation():
    """No pod left, but the Job still names the cause and the deadline."""
    line = reconciler._job_condition_summary("cheap9/crawl-policy-8-x", _BACKOFF_JOB)
    assert line and "BackoffLimitExceeded" in line
    assert "Job has reached the specified backoff limit" in line
    assert "activeDeadlineSeconds=10800" in line


def test_job_conditions_keep_the_two_causes_apart():
    """Paired arm: the defect was that both runs read as ONE opaque sentence.

    Asserting the strings that differ (and that the other cause's reason is
    absent) is what makes this arm bite — a test asserting only "non-empty"
    passes with the old fallback still in place.
    """
    backoff = reconciler._job_condition_summary("cheap9/j1", _BACKOFF_JOB)
    deadline = reconciler._job_condition_summary("cheap9/j2", _DEADLINE_JOB)
    assert backoff and deadline and backoff != deadline
    assert "DeadlineExceeded" in deadline
    assert "BackoffLimitExceeded" not in deadline
    assert "BackoffLimitExceeded" in backoff
    assert "DeadlineExceeded" not in backoff


def test_job_conditions_absent_keeps_the_terse_fallback():
    """No conditions / unreadable Job -> None, so the close path still writes
    its terse non-empty note instead of inventing a reason."""
    assert reconciler._job_condition_summary("cheap9/x", None) is None
    assert reconciler._job_condition_summary("cheap9/x", {}) is None
    assert reconciler._job_condition_summary(
        "cheap9/x", {"status": {"conditions": [
            {"type": "Complete", "status": "True"}]}}) is None
    # a Failed condition that never went True carries no verdict
    assert reconciler._job_condition_summary(
        "cheap9/x", {"status": {"conditions": [
            {"type": "Failed", "status": "False"}]}}) is None


def test_multi_cluster_diagnose_falls_back_to_the_job(monkeypatch):
    """Wiring: when the cluster has no pods left, diagnose must ask the Job.

    The pod-only version returned None here, and `_synthesize_failure_detail`
    then wrote the opaque note while the Job object still held the reason.
    """
    class _FakeClient:
        def __init__(self, cluster):
            self.cluster = cluster

        def pods_for_job(self, name):
            return []

        def job_body(self, name):
            assert name == "crawl-policy-8-x"
            return _BACKOFF_JOB

        def pod_log_tail(self, pod, lines=0):
            raise AssertionError("no pod to read")

    class _FakeCluster:
        name = "cheap9"
        namespace = "scraw"

    class _Launcher(reconciler.MultiClusterLauncher):
        def _session(self):
            class _Q:
                def query(self, *a, **k):
                    return self

                def filter_by(self, **k):
                    return self

                def first(self):
                    return _FakeCluster()

            class _S:
                def query(self, *a, **k):
                    return _Q()

                def close(self):
                    pass

            return _S()

    monkeypatch.setattr(reconciler, "ClusterK8sClient", _FakeClient)
    detail = _Launcher().diagnose("cheap9/crawl-policy-8-x")
    assert detail and "BackoffLimitExceeded" in detail
    assert "pod 已回收" not in detail


def test_legacy_schedules_table_is_not_executed(session):
    cid = _register(session)
    session.add(Schedule(concept_id=cid, cron_expr="* * * * *", timezone="UTC", enabled=True))
    session.commit()
    launcher = _FakeLauncher()
    assert reconcile_once(session, launcher, now=NOW)["launched"] == []
    assert launcher.launched == []


# ─── date-range builder (5.2) ────────────────────────────────────────────────
def test_trailing_date_policy(session):
    cid = _register(session)
    p = _policy(session, cid, date_policy={"mode": "trailing", "days": 7})
    dr, since_last = build_date_range(p, NOW.date())
    assert not since_last
    assert dr.start == "2025-06-08" and dr.end == "2025-06-15"


def test_launch_uses_policy_local_today(session):
    """At 17:00 UTC (= 01:00 next-day Beijing), a trailing policy's range end is
    Beijing's calendar day, not UTC's (fix-observation-time-granularity,
    spec crawl-control-center delta)."""
    cid = _register(session)
    now_cn = datetime(2025, 8, 9, 17, 0, tzinfo=timezone.utc)  # 2025-08-10 01:00 Beijing
    p = _policy(session, cid,
                date_policy={"mode": "trailing", "days": 1},
                timezone="Asia/Shanghai",
                last_run_at=now_cn - timedelta(hours=1),
                cron_expr="0 1 * * *")  # fires 01:00 local
    launcher = _FakeLauncher()
    result = reconciler.launch_policy(session, p, launcher, now=now_cn)
    assert result["status"] == "launched"
    plan = launcher.launched[0][0]
    assert plan.date_range.end == "2025-08-10"      # Beijing today, not UTC 08-09
    assert plan.date_range.start == "2025-08-09"    # trailing 1: [Aug 9, Aug 10]


def test_launch_utc_policy_uses_utc_today(session):
    """A UTC policy is unchanged: the range end is UTC's calendar day."""
    cid = _register(session)
    now = datetime(2025, 8, 9, 17, 0, tzinfo=timezone.utc)
    p = _policy(session, cid,
                date_policy={"mode": "trailing", "days": 1},
                timezone="UTC",
                last_run_at=now - timedelta(hours=1),
                cron_expr="0 * * * *")
    launcher = _FakeLauncher()
    result = reconciler.launch_policy(session, p, launcher, now=now)
    assert result["status"] == "launched"
    plan = launcher.launched[0][0]
    assert plan.date_range.end == "2025-08-09"      # UTC today


def test_explicit_date_policy(session):
    cid = _register(session)
    p = _policy(session, cid, date_policy={"mode": "explicit", "start": "2020-01-01",
                                           "end": "2020-12-31"})
    dr, since_last = build_date_range(p, NOW.date())
    assert not since_last
    assert dr.start == "2020-01-01" and dr.end == "2020-12-31"


def test_since_last_derives_from_watermark(session):
    cid = _register(session)
    session.execute(text(
        "INSERT INTO semantic_observations (concept_id, entity_type, entity_id, date, value, source_used, fetched_at) "
        "VALUES (:c, 'stock', 1, '2025-06-10', '100', 'test-src', :now)"
    ), {"c": cid, "now": NOW})
    session.commit()
    p = _policy(session, cid, date_policy={"mode": "since_last"})
    launcher = _FakeLauncher()
    summary = reconcile_once(session, launcher, now=NOW)
    plan, _ = launcher.launched[0]
    # watermark 2025-06-10 + one daily period -> 2025-06-11
    assert plan.date_range.start == "2025-06-11"
    assert plan.date_range.end == "2025-06-15"
    assert summary["launched"]


# ─── plan-size guardrail (5.3) ───────────────────────────────────────────────
def test_oversized_plan_is_refused(session, monkeypatch):
    cid = _register(session)
    # 2 entities x 15 days (Jun 1..15) = 30 fetches > ceiling 10
    monkeypatch.setattr(reconciler, "POLICY_MAX_FETCHES", 10)
    p = _policy(session, cid)
    launcher = _FakeLauncher()
    summary = reconcile_once(session, launcher, now=NOW)
    assert launcher.launched == []
    assert summary["refused"][0]["estimate"] == 30
    run = session.query(PolicyRun).filter_by(policy_id=p.id).one()
    assert run.status == "failed"
    assert "30" in run.detail and "POLICY_MAX_FETCHES" in run.detail


def test_force_overrides_guardrail(session, monkeypatch):
    cid = _register(session)
    monkeypatch.setattr(reconciler, "POLICY_MAX_FETCHES", 10)
    _policy(session, cid, force=True)
    launcher = _FakeLauncher()
    summary = reconcile_once(session, launcher, now=NOW)
    assert len(summary["launched"]) == 1
    assert summary["launched"][0]["estimate"] == 30


def test_series_mode_estimates_one_fetch_per_entity(session):
    cid = _register(session)
    p = _policy(session, cid, mode="series",
                date_policy={"mode": "explicit", "start": "2020-01-01", "end": "2025-12-31"})
    # get_hist is not bulk_history -> the only concept is unroutable, so the
    # plan is empty for a ROUTING reason. That must be a loud refusal: since
    # 0.5.58 an all-unroutable plan closes as failed without launching a pod
    # (before, it launched one that could only report zeros and closed no_op).
    launcher = _FakeLauncher()
    summary = reconcile_once(session, launcher, now=NOW)
    assert launcher.launched == []
    assert "no bulk_history source for series mode" in summary["refused"][0]["reason"]
    run = session.query(PolicyRun).filter_by(policy_id=p.id).one()
    assert run.status == "failed" and "unroutable" in run.detail
    assert run.plan_cells == 0


# ─── K8sJobLauncher transports (5.4) ─────────────────────────────────────────
def _crawl_plan():
    from fd_open_data_mcp.crawl.plan import CrawlPlan
    return CrawlPlan.model_validate({
        "version": "1", "mode": "per_date",
        "wanted_concepts": [], "entity_scope": {"entity_type": "fund"},
        "date_range": {"start": "2025-06-01", "end": "2025-06-15", "frequency": "daily"},
        "unroutable": [], "unmapped": [],
        "persistence": {"table": "semantic_observations"},
    })


def test_k8s_launcher_in_cluster_posts_configmap_then_job(monkeypatch):
    from types import SimpleNamespace

    from fd_open_data_mcp.refresh.reconciler import K8sJobLauncher
    launcher = K8sJobLauncher(namespace="scraw")
    monkeypatch.setattr(K8sJobLauncher, "_in_cluster", lambda self: True)
    calls = []
    monkeypatch.setattr(K8sJobLauncher, "_k8s_api",
                        lambda self, m, p, b=None: calls.append((m, p, b)) or {})

    name, _cluster_id = launcher.launch(_crawl_plan(), SimpleNamespace(id=7))
    assert name.startswith("crawl-policy-7-")
    (m1, p1, cm), (m2, p2, job) = calls
    assert (m1, p1) == ("POST", "/api/v1/namespaces/scraw/configmaps")
    assert (m2, p2) == ("POST", "/apis/batch/v1/namespaces/scraw/jobs")
    assert cm["metadata"]["name"] == f"{name}-plan"
    assert "plan.json" in cm["data"]
    assert job["metadata"]["name"] == name
    assert job["spec"]["template"]["spec"]["containers"][0]["command"] == [
        "scraw-fd-open-data-mcp", "crawl", "/plan/plan.json"]


@pytest.mark.parametrize("status,expected", [
    ({"active": 1}, "running"),
    ({"succeeded": 1}, "success"),
    ({"failed": 2}, "failed"),
    ({}, "unknown"),
])
def test_k8s_launcher_poll_in_cluster(monkeypatch, status, expected):
    from fd_open_data_mcp.refresh.reconciler import K8sJobLauncher
    launcher = K8sJobLauncher()
    monkeypatch.setattr(K8sJobLauncher, "_in_cluster", lambda self: True)
    monkeypatch.setattr(K8sJobLauncher, "_k8s_api",
                        lambda self, m, p, b=None: {"status": status})
    assert launcher.poll("crawl-policy-7-x") == expected


def _crashed_pod(name="crawl-policy-7-x-abcde"):
    """The incident's pod shape: restartPolicy=OnFailure restarted the dead
    container, so the crash evidence lives in lastState.terminated."""
    return {
        "metadata": {"name": name},
        "status": {"containerStatuses": [{
            "name": "crawler",
            "state": {"waiting": {"reason": "CrashLoopBackOff"}},
            "lastState": {"terminated": {
                "exitCode": 1, "reason": "Error",
                "message": "scrapy import failed"}},
        }]},
    }


def test_k8s_launcher_diagnose_synthesizes_pod_evidence(monkeypatch):
    """diagnose reads lastState.terminated + the pod log tail; the log endpoint
    returns text/plain, so it goes through the raw-text API call."""
    from fd_open_data_mcp.refresh.reconciler import K8sJobLauncher

    launcher = K8sJobLauncher(namespace="scraw")
    monkeypatch.setattr(K8sJobLauncher, "_in_cluster", lambda self: True)
    calls = []
    monkeypatch.setattr(K8sJobLauncher, "_k8s_api",
                        lambda self, m, p, b=None:
                        calls.append((m, p)) or {"items": [_crashed_pod()]})
    monkeypatch.setattr(
        K8sJobLauncher, "_k8s_api_text",
        lambda self, p: calls.append(("TEXT", p))
        or "Traceback (most recent call last):\n"
           "ModuleNotFoundError: No module named 'scrapy'")

    out = launcher.diagnose("crawl-policy-7-x")
    assert out and "exitCode=1" in out and "reason=Error" in out
    assert "crawl-policy-7-x-abcde" in out
    assert "ModuleNotFoundError" in out          # log tail included
    text_path = next(p for m, p in calls if m == "TEXT")
    assert "/pods/crawl-policy-7-x-abcde/log" in text_path
    assert "tailLines=30" in text_path and "container=crawler" in text_path
    get_path = next(p for m, p in calls if m == "GET")
    # pods are found via the Job controller's automatic job-name label
    assert get_path.startswith("/api/v1/namespaces/scraw/pods?labelSelector=")
    assert "job-name%3Dcrawl-policy-7-x" in get_path


def test_k8s_launcher_diagnose_returns_none_when_api_fails(monkeypatch):
    from fd_open_data_mcp.refresh.reconciler import K8sJobLauncher

    launcher = K8sJobLauncher(namespace="scraw")
    monkeypatch.setattr(K8sJobLauncher, "_in_cluster", lambda self: True)

    def boom(self, m, p, b=None):
        raise RuntimeError("api unreachable")

    monkeypatch.setattr(K8sJobLauncher, "_k8s_api", boom)
    assert launcher.diagnose("crawl-policy-7-x") is None


def test_multicluster_launcher_diagnose_routes_to_cluster(session, monkeypatch):
    """The dispatch path ("{cluster}/{job}") resolves the cluster row and
    diagnoses via that cluster's API client."""
    from fd_open_data_mcp.models import Cluster
    from fd_open_data_mcp.refresh.reconciler import ClusterK8sClient, MultiClusterLauncher

    session.add(Cluster(name="tencent", api_server="https://tencent:6443",
                        namespace="scraw", capacity=2))
    session.commit()
    monkeypatch.setattr(ClusterK8sClient, "pods_for_job",
                        lambda self, name: [_crashed_pod("crawl-policy-5-x-z")])
    monkeypatch.setattr(ClusterK8sClient, "pod_log_tail",
                        lambda self, pod, lines=30: "scrapy: crash on import")

    out = MultiClusterLauncher().diagnose("tencent/crawl-policy-5-x")
    assert out and "exitCode=1" in out and "crawl-policy-5-x-z" in out
    assert "scrapy: crash on import" in out
    # unknown cluster / scrapyd-style refs degrade to "no evidence" (the close
    # path then writes its non-empty fallback note)
    assert MultiClusterLauncher().diagnose("ghost/crawl-policy-5-x") is None
    assert MultiClusterLauncher().diagnose("no-cluster-prefix") is None


# ── census auto-refresh hook (add-census-auto-refresh) ───────────────────────

def test_reconcile_refreshes_absent_census(session, monkeypatch):
    """No census rows -> the tick refreshes (with a disabled policy set)."""
    from unittest.mock import patch
    from fd_open_data_mcp.refresh import reconciler
    from fd_open_data_mcp.visibility import census as census_mod

    p = _policy(session, _register(session), enabled=False)
    calls = []
    with patch.object(census_mod, "refresh_census", lambda s: calls.append(s)):
        reconciler.reconcile_once(session, _FakeLauncher(), now=NOW)
    assert len(calls) == 1


def test_reconcile_refreshes_stale_census(session, monkeypatch):
    import datetime as dt
    from unittest.mock import patch
    from fd_open_data_mcp.models import DataCensus
    from fd_open_data_mcp.refresh import reconciler
    from fd_open_data_mcp.visibility import census as census_mod

    session.add(DataCensus(store="gz_master", kind="local", exact=True,
                           sampled_at=dt.datetime.utcnow() - dt.timedelta(hours=48)))
    session.commit()
    calls = []
    with patch.object(census_mod, "refresh_census", lambda s: calls.append(s)):
        reconciler.reconcile_once(session, _FakeLauncher(), now=NOW)
    assert len(calls) == 1


def test_reconcile_skips_fresh_census(session, monkeypatch):
    import datetime as dt
    from unittest.mock import patch
    from fd_open_data_mcp.models import DataCensus
    from fd_open_data_mcp.refresh import reconciler
    from fd_open_data_mcp.visibility import census as census_mod

    session.add(DataCensus(store="gz_master", kind="local", exact=True,
                           sampled_at=dt.datetime.utcnow()))
    session.commit()
    calls = []
    with patch.object(census_mod, "refresh_census", lambda s: calls.append(s)):
        reconciler.reconcile_once(session, _FakeLauncher(), now=NOW)
    assert calls == []


def test_census_failure_does_not_abort_tick(session, monkeypatch):
    """A broken census (e.g. unmigrated DB) leaves the tick's launches intact."""
    from unittest.mock import patch
    from fd_open_data_mcp.refresh import reconciler
    from fd_open_data_mcp.visibility import census as census_mod

    def boom(_s):
        raise RuntimeError("no such table data_census")

    with patch.object(census_mod, "refresh_census", boom):
        summary = reconciler.reconcile_once(session, _FakeLauncher(), now=NOW)
    assert "launched" in summary  # tick completed normally


# ─── job hard runtime ceiling (add-crawl-job-deadline) ───────────────────────
def _fake_cluster(**over):
    from types import SimpleNamespace
    kw = dict(id=9, name="cheap", namespace="scraw",
              image="registry/scraw-fd-open-data-mcp:sha-test",
              runtime_hints=None)
    kw.update(over)
    return SimpleNamespace(**kw)


def test_job_specs_carry_default_active_deadline(monkeypatch):
    """Every launcher-built crawl Job carries the 3h ceiling (10800 s) — TTL
    alone never fires for a Job wedged in Running (2026-11-07 incident)."""
    from types import SimpleNamespace

    from fd_open_data_mcp.refresh.reconciler import (
        DEFAULT_JOB_ACTIVE_DEADLINE_SECONDS, MultiClusterLauncher,
    )

    monkeypatch.delenv(reconciler.JOB_ACTIVE_DEADLINE_ENV, raising=False)
    cluster = _fake_cluster()
    scrapy = MultiClusterLauncher()._scrapy_manifests(
        "job-a", "{}", SimpleNamespace(id=7), cluster)
    monkeypatch.setattr(reconciler, "_read_script", lambda path: "# stub\n")
    direct = MultiClusterLauncher()._direct_manifests(
        "job-b", SimpleNamespace(id=8, script="adhoc", script_args=[]), cluster)
    for docs in (scrapy, direct):
        job = next(d for d in docs if d["kind"] == "Job")
        assert job["spec"]["activeDeadlineSeconds"] == \
            DEFAULT_JOB_ACTIVE_DEADLINE_SECONDS == 10800
        # TTL stays: deadline kills the wedged Job, TTL then reclaims the object
        assert job["spec"]["ttlSecondsAfterFinished"] == 86400


def test_single_cluster_launchers_refuse_direct_policies():
    """Direct policies need the script-mounting launcher.

    Triggering a direct policy through K8sJobLauncher died on
    ``plan.model_dump`` with a NoneType AttributeError (2026-11-08), which reads
    as a broken plan rather than the wrong launcher. The refusal must name the
    launcher that works."""
    from types import SimpleNamespace

    from fd_open_data_mcp.refresh.reconciler import (
        K8sJobLauncher, ScrapydLauncher,
    )

    policy = SimpleNamespace(id=8, name="fund-nav-daily-snapshot", executor="direct")
    for launcher in (K8sJobLauncher(), ScrapydLauncher()):
        with pytest.raises(RuntimeError, match="k8s-multi"):
            launcher.launch(None, policy)


def test_active_deadline_env_override_and_invalid_fallback(monkeypatch):
    """SCRAW_JOB_ACTIVE_DEADLINE_SECONDS overrides; junk/negative falls back    to the default instead of blocking Job creation."""
    from fd_open_data_mcp.refresh.reconciler import _active_deadline_seconds

    monkeypatch.setenv(reconciler.JOB_ACTIVE_DEADLINE_ENV, "120")
    assert _active_deadline_seconds() == 120
    monkeypatch.setenv(reconciler.JOB_ACTIVE_DEADLINE_ENV, "abc")
    assert _active_deadline_seconds() == 10800
    monkeypatch.setenv(reconciler.JOB_ACTIVE_DEADLINE_ENV, "-1")
    assert _active_deadline_seconds() == 10800
    monkeypatch.setenv(reconciler.JOB_ACTIVE_DEADLINE_ENV, "")
    assert _active_deadline_seconds() == 10800


def test_k8s_launcher_poll_reports_deadline_exceeded(monkeypatch):
    """A Failed/Failed-true Job whose condition reason is DeadlineExceeded is
    distinguishable from an ordinary failure."""
    from fd_open_data_mcp.refresh.reconciler import K8sJobLauncher

    status = {"failed": 1, "conditions": [
        {"type": "Failed", "status": "True", "reason": "DeadlineExceeded",
         "message": "Job was active longer than specified deadline"}]}
    launcher = K8sJobLauncher()
    monkeypatch.setattr(K8sJobLauncher, "_in_cluster", lambda self: True)
    monkeypatch.setattr(K8sJobLauncher, "_k8s_api",
                        lambda self, m, p, b=None: {"status": status,
                                                    "spec": {"activeDeadlineSeconds": 60}})
    assert launcher.poll("crawl-policy-7-x") == "deadline_exceeded"
    assert launcher.deadline_seconds("crawl-policy-7-x") == 60


def test_deadline_exceeded_closes_run_with_detail(session):
    """Close path: deadline state -> failed run whose detail names the ceiling,
    so 'wedged' is distinguishable from 'upstream slow' on the ledger."""
    cid = _register(session)
    p = _policy(session, cid, cron_expr="0 0 1 1 *")
    run = PolicyRun(policy_id=p.id, status="running", job_ref="cheap/crawl-policy-1-x",
                    started_at=NOW - timedelta(hours=4))
    session.add(run)
    session.commit()

    class _DeadlineLauncher(_FakeLauncher):
        def deadline_seconds(self, job_ref):
            return 10800

    launcher = _DeadlineLauncher(poll_state="deadline_exceeded",
                                 diagnose_result="pod ... container=crawler "
                                                 "reason=DeadlineExceeded")
    summary = reconcile_once(session, launcher, now=NOW)
    assert summary["probed_closed"] == 1
    assert run.status == "failed"
    assert "deadline exceeded" in run.detail
    assert "10800s" in run.detail
    assert "DeadlineExceeded" in run.detail      # pod evidence appended
    # No progress was ever reported -> the close must say so positively, so a
    # gate can count "deadline with no location" separately (opaque marker).
    assert "reason-opaque" in run.detail


def test_deadline_close_carries_the_last_progress_location(session):
    """restore-astock-daily-freshness D1: a deadline kill must name where it died.

    The body writes ``"<item>|<done>/<planned>"`` on every completed symbol; the
    reconciler folds that into the detail and clears the stale value so the next
    run does not inherit it."""
    cid = _register(session)
    p = _policy(session, cid, cron_expr="0 0 1 1 *")
    run = PolicyRun(policy_id=p.id, status="running", job_ref="cheap/crawl-policy-1-x",
                    started_at=NOW - timedelta(hours=4), progress="600519|820/5203")
    session.add(run)
    session.commit()

    class _DeadlineLauncher(_FakeLauncher):
        def deadline_seconds(self, job_ref):
            return 10800

    launcher = _DeadlineLauncher(poll_state="deadline_exceeded")
    reconcile_once(session, launcher, now=NOW)
    assert "600519" in run.detail, "the symbol being processed must be named"
    assert "820/5203" in run.detail, "the completed count must be readable"
    assert "reason-opaque" not in run.detail, "a located deadline is not opaque"
    assert run.progress is None, "stale progress must not leak into the next run"


def test_k8s_launcher_poll_deadline_without_failed_counter(monkeypatch):
    """Regression (found live 2026-11-08): a Job killed by activeDeadlineSeconds
    BEFORE any pod was created has no status.failed counter — only conditions.
    Reading "unknown" left its policy_runs row dangling in `running` forever."""
    from types import SimpleNamespace

    from fd_open_data_mcp.refresh.reconciler import (
        ClusterK8sClient, K8sJobLauncher,
    )

    starved = {"conditions": [
        {"type": "FailureTarget", "status": "True", "reason": "DeadlineExceeded",
         "message": "Job was active longer than specified deadline"},
        {"type": "Failed", "status": "True", "reason": "DeadlineExceeded",
         "message": "Job was active longer than specified deadline"},
    ], "ready": 0, "startTime": "2026-11-07T17:55:51Z"}

    launcher = K8sJobLauncher()
    monkeypatch.setattr(K8sJobLauncher, "_in_cluster", lambda self: True)
    monkeypatch.setattr(K8sJobLauncher, "_k8s_api",
                        lambda self, m, p, b=None: {"status": starved})
    assert launcher.poll("crawl-policy-1-x") == "deadline_exceeded"

    # a plain Failed=True condition with no counter is still terminal
    plain = {"conditions": [{"type": "Failed", "status": "True",
                             "reason": "BackoffLimitExceeded"}]}
    monkeypatch.setattr(K8sJobLauncher, "_k8s_api",
                        lambda self, m, p, b=None: {"status": plain})
    assert launcher.poll("crawl-policy-1-x") == "failed"

    # active Job stays running even though it may later be deadline-killed
    monkeypatch.setattr(K8sJobLauncher, "_k8s_api",
                        lambda self, m, p, b=None: {"status": {"active": 1}})
    assert launcher.poll("crawl-policy-1-x") == "running"

    # multi-cluster path (ClusterK8sClient) carries the same rule
    client = ClusterK8sClient(SimpleNamespace(
        name="cheap", api_server="https://x:6443", namespace="scraw"))
    monkeypatch.setattr(ClusterK8sClient, "_api",
                        lambda self, m, p, b=None: {"status": starved})
    assert client.job_status("crawl-policy-1-x") == "deadline_exceeded"


def test_kubectl_poll_reads_json_not_positional_jsonpath(monkeypatch):
    """Regression (found live 2026-11-08 against a real quota-starved Job):
    the kubectl branch used to read ``active succeeded failed`` positionally from
    a jsonpath string, and jsonpath emits NOTHING for an absent field — so a
    starved deadline Job's conditions slid left into the ``succeeded`` slot and
    poll() reported ``success`` for a Job that never created a pod. The branch
    now takes ``-o json`` and shares ``_job_state``."""
    import json

    from fd_open_data_mcp.refresh.reconciler import K8sJobLauncher

    starved = {"conditions": [
        {"type": "FailureTarget", "status": "True", "reason": "DeadlineExceeded"},
        {"type": "Failed", "status": "True", "reason": "DeadlineExceeded"},
    ], "startTime": "2026-11-07T19:33:40Z"}
    launcher = K8sJobLauncher()
    monkeypatch.setattr(K8sJobLauncher, "_in_cluster", lambda self: False)
    monkeypatch.setattr(K8sJobLauncher, "_kubectl",
                        lambda self, *a, **kw: json.dumps({"status": starved}))
    assert launcher.poll("crawl-policy-1-x") == "deadline_exceeded"

    monkeypatch.setattr(K8sJobLauncher, "_kubectl",
                        lambda self, *a, **kw: json.dumps(
                            {"status": {"succeeded": 1}}))
    assert launcher.poll("crawl-policy-1-x") == "success"

    # a job that vanished (kubectl non-zero) stays 'unknown', never a verdict
    def _boom(self, *a, **kw):
        raise RuntimeError("Error from server (NotFound)")

    monkeypatch.setattr(K8sJobLauncher, "_kubectl", _boom)
    assert launcher.poll("crawl-policy-1-x") == "unknown"


def test_cancel_job_delete_cascades_so_the_crawler_pod_dies(monkeypatch):
    """取消一次爬取要真的杀掉那个 pod。

    `cancel_run` 删的是一个**还在跑**的 Job。裸 DELETE 不带 DeleteOptions 时
    API 按 `propagationPolicy: Orphan` 处理：Job 消失，pod 被摘掉 ownerReference
    继续跑 —— 那不是「取消」，是「换了个没人管的方式继续烧 CPU」。
    2026-11-15 在登同一条链的登录站上实测过这个形态（三个 reclaim 留下三个
    无 owner 的 pod），这里是同一行的另一半。

    判据落在**请求本身**：集群侧「Job 已经没了」在改动前后一模一样。
    """
    from fd_open_data_mcp.refresh.reconciler import K8sJobLauncher

    launcher = K8sJobLauncher()
    calls: list[tuple[str, str, dict | None]] = []
    monkeypatch.setattr(K8sJobLauncher, "_in_cluster", lambda self: True)
    monkeypatch.setattr(
        K8sJobLauncher, "_k8s_api",
        lambda self, m, p, b=None: calls.append((m, p, b)) or {})

    assert launcher.delete("crawl-policy-1-abc") is True
    method, path, body = calls[-1]
    assert method == "DELETE" and path.endswith("/jobs/crawl-policy-1-abc")
    assert body is not None, (
        "DELETE 没带 DeleteOptions —— API 默认 Orphan，爬虫 pod 会一直跑下去")
    assert body.get("propagationPolicy") == "Background", (
        f"传播策略是 {body.get('propagationPolicy')!r}，必须是 Background："
        "Foreground 会让面板的取消请求阻塞到 pod 真正退出")

    # kubectl 那半（本地/dev）也要级联，两个传输不许行为不一致
    seen: list[tuple[str, ...]] = []
    monkeypatch.setattr(K8sJobLauncher, "_in_cluster", lambda self: False)
    monkeypatch.setattr(K8sJobLauncher, "_kubectl",
                        lambda self, *a, **kw: seen.append(a) or "")
    launcher.delete("crawl-policy-1-abc")
    assert any(x.startswith("--cascade") for x in seen[-1]), (
        f"kubectl delete 没带 --cascade（收到 {seen[-1]}）")


def test_multicluster_cancel_job_delete_cascades(monkeypatch):
    """多集群那条路（ClusterK8sClient.delete_job）同样要级联。"""
    from types import SimpleNamespace

    from fd_open_data_mcp.refresh.reconciler import ClusterK8sClient

    client = ClusterK8sClient(SimpleNamespace(
        name="cheap", api_server="https://x:6443", namespace="scraw"))
    calls: list[tuple[str, str, dict | None]] = []
    monkeypatch.setattr(ClusterK8sClient, "_api",
                        lambda self, m, p, b=None: calls.append((m, p, b)) or {})

    assert client.delete_job("crawl-policy-1-abc") is True
    method, path, body = calls[-1]
    assert method == "DELETE" and path.endswith("/jobs/crawl-policy-1-abc")
    assert body and body.get("propagationPolicy") == "Background"


def test_direct_job_command_carries_no_dsn(monkeypatch):
    """The DSN must never ride on the command line (stop-passing-dsn-on-argv).

    It used to be appended as ``--db-url "$FD_OPEN_DATA_MCP_DATABASE_URL"``,
    which expanded the password into the Job spec's container command (readable
    with ``kubectl get pods -o yaml``) and into ``/proc/<pid>/cmdline``. The
    value already arrives through ``FD_OPEN_DATA_MCP_DATABASE_URL`` in the env.
    """
    from types import SimpleNamespace as NS
    from fd_open_data_mcp.refresh import reconciler
    from fd_open_data_mcp.refresh.reconciler import MultiClusterLauncher

    monkeypatch.setattr(reconciler, "_read_script", lambda path: "# stub\n")
    cluster = _fake_cluster()
    docs = MultiClusterLauncher()._direct_manifests(
        "job-c", NS(id=9, script="adhoc", script_args=["--universe", "--limit", "1"]),
        cluster)
    job = next(d for d in docs if d["kind"] == "Job")
    command = job["spec"]["template"]["spec"]["containers"][0]["command"]
    shell = command[-1]
    assert "--db-url" not in shell
    assert "postgresql" not in shell and "psycopg2" not in shell
    assert shell.endswith("--universe --limit 1")


def test_common_env_takes_credentials_from_the_secret(monkeypatch):
    """DB/Redis URLs must arrive via secretKeyRef, never a literal value.

    Measured 2026-11-08: the cheap cluster's ``clusters.runtime_hints`` carried
    the DSN with its password, and ``_common_env`` wrote it as ``value:``, so
    the credential sat in every Job spec (readable with ``get pods``).
    """
    from types import SimpleNamespace as NS
    from fd_open_data_mcp.refresh.reconciler import MultiClusterLauncher

    launcher = MultiClusterLauncher(database_url="postgresql://u:p@h/db",
                                    redis_url="redis://:pw@h:6379/0")
    cluster = NS(id=9, name="cheap", namespace="scraw",
                 runtime_hints={"database_url": "postgresql://u:p@h/db"})
    env = {e["name"]: e for e in launcher._common_env(cluster)}

    for name in ("FD_OPEN_DATA_MCP_DATABASE_URL", "REDIS_URL"):
        assert "value" not in env[name], env[name]
        ref = env[name]["valueFrom"]["secretKeyRef"]
        assert ref["name"] == "fd-db-secret"
    assert env["FD_OPEN_DATA_MCP_DATABASE_URL"]["valueFrom"]["secretKeyRef"]["key"] == "DATABASE_URL"
    assert env["REDIS_URL"]["valueFrom"]["secretKeyRef"]["key"] == "REDIS_URL"


def test_common_env_passes_the_retention_gate_through(monkeypatch):
    """集群 Job 必须继承闸门档位——否则 enforce 只对服务端生效、爬虫侧永远 off。

    这是"同一条规则在两处各有一套行为"的典型形态：`FD_RETENTION_GATE` 之前只在两份
    服务端清单里配过，派出去的 Job 根本没有这个 env，于是大批量写观测的那一侧不受约束。
    """
    from types import SimpleNamespace
    from fd_open_data_mcp.refresh.reconciler import MultiClusterLauncher

    launcher = MultiClusterLauncher()
    cluster = SimpleNamespace(id=9, name="cheap", runtime_hints=None)

    monkeypatch.setenv("FD_RETENTION_GATE", "enforce")
    env = {e["name"]: e for e in launcher._common_env(cluster)}
    assert env.get("FD_RETENTION_GATE", {}).get("value") == "enforce"

    monkeypatch.delenv("FD_RETENTION_GATE", raising=False)
    env2 = {e["name"]: e for e in launcher._common_env(cluster)}
    assert "FD_RETENTION_GATE" not in env2, "不设档位时不要凭空写一个值进去"


# ── 2026-11-14: 判不出的时候说「判不出」，不要替它编一个原因 ─────────────────
def test_diagnosis_error_travels_into_the_detail(monkeypatch):
    """API 查询失败时，detail 必须点名失败本身。

    实况：policy 2659 连续三天失败，detail 全是「pod 已回收，无终态可抓」，
    而上游其实是东财封机房出口——那句话把一次「问不到」写成了「没什么可问」，
    让封禁多藏了三天。
    """
    from fd_open_data_mcp.refresh.reconciler import (
        K8sJobLauncher, _synthesize_failure_detail,
    )

    launcher = K8sJobLauncher(namespace="scraw")
    monkeypatch.setattr(K8sJobLauncher, "_in_cluster", lambda self: True)

    def boom(self, m, p, b=None):
        raise PermissionError("pods is forbidden: User cannot list resource")

    monkeypatch.setattr(K8sJobLauncher, "_k8s_api", boom)
    detail = _synthesize_failure_detail(launcher, "crawl-policy-2659-x")

    assert "PermissionError" in detail
    assert "诊断查询失败" in detail
    assert "pod 已回收" not in detail


def test_reclaimed_pod_keeps_the_original_wording(monkeypatch):
    """pod 列表查得到但为空 = 真回收了：这条要保住原文案，别把两种情形混成一句。"""
    from fd_open_data_mcp.refresh.reconciler import (
        K8sJobLauncher, _synthesize_failure_detail,
    )

    launcher = K8sJobLauncher(namespace="scraw")
    monkeypatch.setattr(K8sJobLauncher, "_in_cluster", lambda self: True)
    monkeypatch.setattr(K8sJobLauncher, "_k8s_api",
                        lambda self, m, p, b=None: {"items": []})

    detail = _synthesize_failure_detail(launcher, "crawl-policy-2659-x")
    assert "pod 已回收" in detail


def test_diagnose_that_raises_itself_is_reported_not_swallowed():
    """launcher.diagnose 抛异常（不是返回 None）也要留下原因，且不能把关行打断。"""
    from fd_open_data_mcp.refresh.reconciler import _synthesize_failure_detail

    class Raising:
        def diagnose(self, job_ref):
            raise RuntimeError("client exploded")

    detail = _synthesize_failure_detail(Raising(), "cheap/job-1")
    assert "诊断未完成" in detail and "RuntimeError" in detail


# ─── the Job object outlives the pod (2026-11-17) ────────────────────────────
# Live evidence these fixtures come from: on 2026-11-17 two failed jobs on
# cheap9/scraw had 0 pods left (reaped) while their own status.conditions still
# named two DIFFERENT causes — crawl-policy-8 BackoffLimitExceeded,
# crawl-policy-2659 DeadlineExceeded. Reading only the pods wrote the same
# "pod 已回收，无终态可抓" for both, which crawl-run-telemetry forbids
# ("该合成 SHALL NOT 因 pod 随后被回收而失效").

_BACKOFF_JOB = {
    "spec": {"activeDeadlineSeconds": 10800},
    "status": {"conditions": [
        {"type": "FailureTarget", "status": "True",
         "reason": "BackoffLimitExceeded",
         "message": "Job has reached the specified backoff limit"},
        {"type": "Failed", "status": "True",
         "reason": "BackoffLimitExceeded",
         "message": "Job has reached the specified backoff limit"},
    ]},
}
_DEADLINE_JOB = {
    "spec": {"activeDeadlineSeconds": 10800},
    "status": {"conditions": [
        {"type": "FailureTarget", "status": "True",
         "reason": "DeadlineExceeded",
         "message": "Job was active longer than specified deadline"},
        {"type": "Failed", "status": "True",
         "reason": "DeadlineExceeded",
         "message": "Job was active longer than specified deadline"},
    ]},
}


def test_job_conditions_survive_pod_reclamation():
    """No pod left, but the Job still names the cause and the deadline."""
    line = reconciler._job_condition_summary("cheap9/crawl-policy-8-x", _BACKOFF_JOB)
    assert line and "BackoffLimitExceeded" in line
    assert "Job has reached the specified backoff limit" in line
    assert "activeDeadlineSeconds=10800" in line


def test_job_conditions_keep_the_two_causes_apart():
    """Paired arm: the defect was that both runs read as ONE opaque sentence.

    Asserting the strings that differ (and that the other cause's reason is
    absent) is what makes this arm bite — an arm asserting only "non-empty"
    stays green with the old fallback still in place.
    """
    backoff = reconciler._job_condition_summary("cheap9/j1", _BACKOFF_JOB)
    deadline = reconciler._job_condition_summary("cheap9/j2", _DEADLINE_JOB)
    assert backoff and deadline and backoff != deadline
    assert "DeadlineExceeded" in deadline
    assert "BackoffLimitExceeded" not in deadline
    assert "BackoffLimitExceeded" in backoff
    assert "DeadlineExceeded" not in backoff


def test_job_conditions_absent_keeps_the_terse_fallback():
    """No conditions / unreadable Job -> None, so the close path still writes
    its terse non-empty note instead of inventing a reason."""
    assert reconciler._job_condition_summary("cheap9/x", None) is None
    assert reconciler._job_condition_summary("cheap9/x", {}) is None
    assert reconciler._job_condition_summary(
        "cheap9/x", {"status": {"conditions": [
            {"type": "Complete", "status": "True"}]}}) is None
    # a Failed condition that never went True carries no verdict
    assert reconciler._job_condition_summary(
        "cheap9/x", {"status": {"conditions": [
            {"type": "Failed", "status": "False"}]}}) is None


def test_k8s_launcher_diagnose_asks_the_job_when_pods_are_gone(monkeypatch):
    """In-cluster transport: pods gone -> the Job body is read, not skipped.

    Both transports get their own arm because a fallback wired into only one
    of them leaves the other deployment shape as opaque as before.
    """
    from fd_open_data_mcp.refresh.reconciler import K8sJobLauncher

    calls: list[str] = []

    def fake_api(self, method, path, body=None):
        calls.append(path)
        if "/pods" in path:
            return {"items": []}
        assert path.endswith("/jobs/crawl-policy-8-x"), path
        return _BACKOFF_JOB

    monkeypatch.setattr(K8sJobLauncher, "_in_cluster", lambda self: True)
    monkeypatch.setattr(K8sJobLauncher, "_k8s_api", fake_api)

    detail = K8sJobLauncher(namespace="scraw").diagnose("crawl-policy-8-x")
    assert detail and "BackoffLimitExceeded" in detail
    assert "pod 已回收" not in detail
    assert any("/jobs/crawl-policy-8-x" in c for c in calls)


def test_multi_cluster_diagnose_falls_back_to_the_job(monkeypatch):
    """Wiring: when the cluster has no pods left, diagnose must ask the Job.

    The pod-only version returned None here, and `_synthesize_failure_detail`
    then wrote the opaque note while the Job object still held the reason.
    """
    from types import SimpleNamespace

    from fd_open_data_mcp.refresh.reconciler import MultiClusterLauncher

    class _FakeClient:
        def __init__(self, cluster):
            self.cluster = cluster

        def pods_for_job(self, name):
            return []

        def job_body(self, name):
            assert name == "crawl-policy-8-x"
            return _BACKOFF_JOB

        def pod_log_tail(self, pod, lines=0):
            raise AssertionError("no pod to read")

    class _FakeSession:
        def query(self, *a, **k):
            return self

        def filter_by(self, **k):
            return self

        def first(self):
            return SimpleNamespace(name="cheap9", namespace="scraw",
                                   id=9, runtime_hints=None)

        def close(self):
            pass

    monkeypatch.setattr(reconciler, "ClusterK8sClient", _FakeClient)
    monkeypatch.setattr(MultiClusterLauncher, "_session", lambda self: _FakeSession())

    detail = MultiClusterLauncher().diagnose("cheap9/crawl-policy-8-x")
    assert detail and "BackoffLimitExceeded" in detail
    assert "pod 已回收" not in detail



# ── 原子单飞占位（fix-reconciler-single-flight-race）─────────────────────────


def test_concurrent_trigger_only_one_claims(session, monkeypatch):
    """同刻两个触发：只有一个能占位，另一个撞唯一索引——不得双 running。

    用 plan_crawl 的调用时机模拟并发窗口：旧实现先 SELECT、在 plan_crawl 里
    才插入，故这里第二个触发能插入成功 ⇒ 两条 running（旧码红）。新实现先
    INSERT 占位，第二个触发在唯一索引上冲突 ⇒ 只有一条。
    """
    from sqlalchemy.exc import IntegrityError
    from fd_open_data_mcp import db as dbmod

    cid = _register(session)
    p = _policy(session, cid)
    real_plan = reconciler.plan_crawl
    outcome: dict = {}

    def racing_plan(*a, **k):
        other = dbmod.get_database().get_session()
        other.add(PolicyRun(policy_id=p.id, status="running", started_at=NOW))
        try:
            other.commit()
            outcome["second_claim"] = "inserted"
        except IntegrityError:
            other.rollback()
            outcome["second_claim"] = "rejected"
        finally:
            other.close()
        return real_plan(*a, **k)

    monkeypatch.setattr(reconciler, "plan_crawl", racing_plan)
    result = reconciler.launch_policy(session, p, _FakeLauncher(), now=NOW)

    session.expire_all()
    running = session.query(PolicyRun).filter_by(policy_id=p.id, status="running").all()
    assert result["status"] == "launched"
    assert len(running) == 1, "并发触发不得留下两条 running"
    assert outcome["second_claim"] == "rejected", "第二个触发必须被原子占位挡住"


def test_plan_failure_releases_the_claim(session, monkeypatch):
    """占位后规划失败 ⇒ 占位标 failed，不留僵尸 running。"""
    cid = _register(session)
    p = _policy(session, cid)
    monkeypatch.setattr(reconciler, "plan_crawl",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("planner down")))

    with pytest.raises(RuntimeError):
        reconciler.launch_policy(session, p, _FakeLauncher(), now=NOW)

    session.expire_all()
    runs = session.query(PolicyRun).filter_by(policy_id=p.id).all()
    assert [r.status for r in runs] == ["failed"]
    assert "planner down" in (runs[0].detail or "")
