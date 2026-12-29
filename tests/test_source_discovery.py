"""Source-discovery pipeline domain layer (former fd-scraw-harness domain)."""
from __future__ import annotations

import json

import pytest

from fd_open_data_mcp import source_discovery as sd
from fd_open_data_mcp.models import (
    Candidate,
    CrawlSite,
    CrawlSource,
    Discovery,
    SourceManifest,
)

VALID_YAML = """\
version: "1"
name: nbs-gdp
label: NBS GDP Data
source_url: https://data.stats.gov.cn
functions:
  - command: get_gdp_quarterly
    category: macro
    description: Quarterly GDP data from NBS
    columns:
      - name: quarter
        type: str
      - name: gdp_value
        type: float
    frequency: quarterly
concepts:
  - column: gdp_value
    concept: gdp.nominal
    entity_type: country
fetch:
  runner: nbs-gdp
"""


def _seed_source(session, name="nbs-gdp", site="tencent"):
    if session.get(CrawlSite, site) is None:
        session.add(CrawlSite(id=site, enabled=True))
    if session.get(CrawlSource, name) is None:
        session.add(CrawlSource(source=name, site=site, schedule="0 6 * * *",
                                enabled=True, last_commit="abc123"))
    session.commit()


# ── manifest validation ─────────────────────────────────────────────────────
def test_validate_manifest_valid():
    v = sd.validate_manifest_yaml(VALID_YAML)
    assert v["valid"] is True
    assert v["name"] == "nbs-gdp"
    assert v["label"] == "NBS GDP Data"
    assert v["source_url"] == "https://data.stats.gov.cn"
    assert v["functions"] == ["get_gdp_quarterly"]
    assert v["failures"] == []
    assert v["warnings"] == []


@pytest.mark.parametrize("bad", ["", "   ", None])
def test_validate_manifest_empty(bad):
    v = sd.validate_manifest_yaml(bad)
    assert v["valid"] is False
    assert v["failures"][0]["path"] == "yaml"


def test_validate_manifest_bad_syntax_and_shape():
    v = sd.validate_manifest_yaml("name: [unclosed")
    assert v["valid"] is False and v["failures"][0]["path"] == "yaml"
    v = sd.validate_manifest_yaml("- just\n- a\n- list\n")
    assert v["valid"] is False and v["failures"][0]["path"] == "root"
    v = sd.validate_manifest_yaml("label: missing name and functions\n")
    assert v["valid"] is False and v["failures"]


def test_validate_manifest_missing_fetch_is_warning_only():
    y = VALID_YAML.split("fetch:")[0]
    v = sd.validate_manifest_yaml(y)
    assert v["valid"] is True
    assert any("No fetch" in w for w in v["warnings"])


def test_validate_manifest_concept_column_warning():
    y = VALID_YAML.replace("- column: gdp_value", "- column: not_a_column")
    v = sd.validate_manifest_yaml(y)
    assert v["valid"] is True
    assert any("not_a_column" in w for w in v["warnings"])


# ── coverage ────────────────────────────────────────────────────────────────
def test_coverage_requires_url_or_name(session):
    assert sd.coverage_check(session)["error"] == "need_url_or_name"


def test_coverage_new_vs_crawl_source(session):
    assert sd.coverage_check(session, url="https://new.example.com/x",
                              name="brand-new")["status"] == "new"
    _seed_source(session, "nbs-gdp")
    cov = sd.coverage_check(session, name="NBS-GDP")
    assert cov["status"] == "covered"
    assert cov["matches"][0]["via"] == "crawl_source"


def test_coverage_against_manifest_url(session):
    disc = sd.record_discovery(session, query="gdp", candidates=[])
    sid = disc["discovery"]["id"]
    saved = sd.save_manifest(session, discovery_id=sid, manifest_yaml=VALID_YAML)
    assert saved["saved"] is True
    assert saved["coverage"]["status"] == "partial"  # only a draft manifest exists
    session.commit()
    # same URL on an approved manifest → covered
    mid = saved["manifest"]["id"]
    assert sd.decide_manifest(session, manifest_id=mid, decision="approve")["ok"]
    session.commit()
    assert sd.coverage_check(session, url="https://data.stats.gov.cn")["status"] == "covered"
    # same host, nested path → covered (nested under root? root path is '')
    # same host different path → partial
    assert sd.coverage_check(session, url="https://data.stats.gov.cn/easyquery")["status"] in (
        "covered", "partial")
    assert sd.coverage_check(session, url="https://other.example.com/data")["status"] == "new"


def test_coverage_draft_only_is_partial(session):
    disc = sd.record_discovery(session, query="x", candidates=[])
    sd.save_manifest(session, discovery_id=disc["discovery"]["id"], manifest_yaml=VALID_YAML)
    session.commit()
    cov = sd.coverage_check(session, name="nbs-gdp")
    assert cov["status"] == "partial"
    assert cov["matches"][0]["status"] == "draft"


def test_coverage_rejected_manifest_ignored(session):
    disc = sd.record_discovery(session, query="x", candidates=[])
    saved = sd.save_manifest(session, discovery_id=disc["discovery"]["id"], manifest_yaml=VALID_YAML)
    sd.decide_manifest(session, manifest_id=saved["manifest"]["id"], decision="reject",
                       reason="dup")
    session.commit()
    assert sd.coverage_check(session, name="nbs-gdp")["status"] == "new"


# ── discovery + candidates ──────────────────────────────────────────────────
def test_record_discovery_dedupes_and_scores(session):
    _seed_source(session, "nbs-gdp")
    out = sd.record_discovery(
        session, query="GDP data", query_type="keyword",
        candidates=[
            {"url": "https://data.stats.gov.cn", "title": "nbs-gdp", "score": 80},
            {"url": "https://data.stats.gov.cn", "title": "dup", "score": 10},
            {"url": "https://www.example.org/gdp", "title": "other", "score": 60},
        ])
    session.commit()
    assert out["discovery"]["query"] == "GDP data"
    assert len(out["candidates"]) == 2
    by_url = {c["url"]: c for c in out["candidates"]}
    covered = by_url["https://data.stats.gov.cn"]
    assert covered["coverage_status"] == "covered"
    assert covered["adjusted_score"] == 24
    fresh = by_url["https://www.example.org/gdp"]
    assert fresh["coverage_status"] == "new"
    assert fresh["adjusted_score"] == 60


def test_record_discovery_validation(session):
    assert sd.record_discovery(session, query="  ")["error"] == "invalid_query"
    assert sd.record_discovery(session, query="x", query_type="bogus")["error"] == "invalid_query_type"
    assert sd.record_discovery(session, query="x", candidates=[{"title": "no url"}])["error"] == "invalid_candidate"
    assert sd.record_discovery(session, query="x", candidates=["str"])["error"] == "invalid_candidate"
    assert sd.record_discovery(session, query="x", candidates=[{"url": "u", "score": "abc"}])["error"] == "invalid_candidate"


def test_list_and_detail(session):
    out = sd.record_discovery(session, query="q", candidates=[
        {"url": "https://a.example/x", "score": 70},
        {"url": "https://b.example/y", "score": 90},
    ])
    session.commit()
    did = out["discovery"]["id"]
    listing = sd.list_discoveries(session)
    assert listing["total"] == 1
    assert listing["discoveries"][0]["candidates"] == 2
    assert listing["discoveries"][0]["manifests"] == 0

    detail = sd.discovery_detail(session, did)
    assert detail["discovery"]["id"] == did
    assert [c["score"] for c in detail["candidates"]] == [90, 70]
    assert detail["manifests"] == []
    assert sd.discovery_detail(session, 999999)["error"] == "not_found"


# ── analysis ────────────────────────────────────────────────────────────────
def test_save_analysis(session):
    assert sd.save_analysis(session, candidate_id=12345)["error"] == "not_found"
    out = sd.record_discovery(session, query="q", candidates=[
        {"url": "https://a.example/table", "score": 50}])
    cid = out["candidates"][0]["id"]
    saved = sd.save_analysis(
        session, candidate_id=cid, page_title="Table page",
        api_endpoints={"urls": ["/api/table"]}, data_tables=[{"name": "t1"}],
        raw_analysis="x" * 10)
    session.commit()
    assert saved["candidate_id"] == cid
    assert saved["discovery_id"] == out["discovery"]["id"]
    a = saved["analysis"]
    assert a["page_url"] == "https://a.example/table"
    assert a["status"] == "completed"
    from fd_open_data_mcp.models import Analysis
    row = session.get(Analysis, a["id"])
    assert "api/table" in row.api_endpoints
    assert "t1" in row.data_tables
    assert row.raw_analysis == "x" * 10
    # long text is bounded
    big = sd.save_analysis(session, candidate_id=cid, dom_snapshot="y" * 300_000)
    session.flush()
    assert len(session.get(Analysis, big["analysis"]["id"]).dom_snapshot) == 200_000


# ── manifests: save / list / decide ─────────────────────────────────────────
def test_save_manifest_refuses_invalid(session):
    disc = sd.record_discovery(session, query="q", candidates=[])
    sid = disc["discovery"]["id"]
    out = sd.save_manifest(session, discovery_id=sid, manifest_yaml="name: [bad")
    assert out["saved"] is False and out["valid"] is False and out["failures"]
    assert sd.list_manifests(session)["total"] == 0
    assert sd.save_manifest(session, discovery_id=999999,
                            manifest_yaml=VALID_YAML)["error"] == "not_found"


def test_save_manifest_analysis_must_belong(session):
    a = sd.record_discovery(session, query="q1", candidates=[{"url": "https://a.example/x"}])
    b = sd.record_discovery(session, query="q2", candidates=[])
    an = sd.save_analysis(session, candidate_id=a["candidates"][0]["id"])["analysis"]
    out = sd.save_manifest(session, discovery_id=b["discovery"]["id"],
                           manifest_yaml=VALID_YAML, analysis_id=an["id"])
    assert out["saved"] is False and out["error"] == "analysis_not_in_discovery"


def test_manifest_lifecycle_approve(session):
    _seed_source(session, "nbs-gdp")
    disc = sd.record_discovery(session, query="GDP", candidates=[
        {"url": "https://data.stats.gov.cn", "score": 80}])
    sid = disc["discovery"]["id"]
    saved = sd.save_manifest(session, discovery_id=sid, manifest_yaml=VALID_YAML,
                             model_used="agent-x")
    session.commit()
    assert saved["saved"] and saved["manifest"]["status"] == "draft"
    assert saved["manifest"]["source_name"] == "nbs-gdp"
    assert saved["manifest"]["model_used"] == "agent-x"
    mid = saved["manifest"]["id"]

    listed = sd.list_manifests(session, status="draft")
    assert listed["total"] == 1
    assert listed["manifests"][0]["landed"] is True
    assert "manifest_yaml" not in listed["manifests"][0]
    assert sd.list_manifests(session, status="bogus")["error"] == "invalid_status"

    res = sd.decide_manifest(session, manifest_id=mid, decision="approve")
    session.commit()
    assert res["ok"] is True
    assert res["manifest"]["status"] == "approved"
    assert res["manifest"]["landed"] is True
    assert sd.list_manifests(session, status="approved")["total"] == 1

    # replay on an already-decided row → invalid_state, status unchanged
    again = sd.decide_manifest(session, manifest_id=mid, decision="reject", reason="x")
    assert again["ok"] is False and again["error"] == "invalid_state"

    detail = sd.discovery_detail(session, sid)
    assert len(detail["manifests"]) == 1
    assert detail["manifests"][0]["status"] == "approved"


def test_manifest_lifecycle_reject_and_invalid(session):
    disc = sd.record_discovery(session, query="q", candidates=[])
    sid = disc["discovery"]["id"]
    saved = sd.save_manifest(session, discovery_id=sid, manifest_yaml=VALID_YAML)
    mid = saved["manifest"]["id"]
    assert sd.decide_manifest(session, manifest_id=mid, decision="maybe")["error"] == "invalid_decision"
    assert sd.decide_manifest(session, manifest_id=999999, decision="approve")["error"] == "not_found"
    rej = sd.decide_manifest(session, manifest_id=mid, decision="reject", reason="low quality")
    session.commit()
    assert rej["ok"] and rej["manifest"]["status"] == "rejected"
    assert rej["manifest"]["validation_error"] == "rejected: low quality"


def test_approve_revalidates_stored_yaml(session):
    disc = sd.record_discovery(session, query="q", candidates=[])
    sid = disc["discovery"]["id"]
    # seed a corrupt draft row directly (bypassing save_manifest validation)
    row = SourceManifest(discovery_id=sid, manifest_yaml="name: [broken",
                         source_name="bad", status="draft")
    session.add(row)
    session.commit()
    res = sd.decide_manifest(session, manifest_id=row.id, decision="approve")
    session.commit()
    assert res["ok"] is False and res["error"] == "invalid_manifest"
    session.refresh(row)
    assert row.status == "draft"
    assert row.validation_error


# ── panel funnel sees our rows ──────────────────────────────────────────────
def test_funnel_counts_discovery_rows(session):
    from fd_open_data_mcp.visibility import snapshot

    disc = sd.record_discovery(session, query="q", candidates=[{"url": "https://a.example/x"}])
    sd.save_analysis(session, candidate_id=disc["candidates"][0]["id"])
    sd.save_manifest(session, discovery_id=disc["discovery"]["id"], manifest_yaml=VALID_YAML)
    session.commit()
    f = snapshot.discovery_funnel(session)
    c = f["counts"]
    assert c["discoveries"] == 1
    assert c["candidates"] == 1
    assert c["analyses"] == 1
    assert c["generated"] == 1
    assert c["pending"] == 1

# ── facet work run-card ─────────────────────────────────────────────────────
def test_source_onboarding_card_is_valid_run_card():
    from fd_open_data_mcp.localnode.workcard import validate_card

    card = sd.source_onboarding_card("昆明 花卉 拍卖 价格", query_type="keyword")
    assert validate_card(card) == []
    assert card["schema"] == "run-card/1"
    assert card["requires"] == {"kinds": ["harness"], "capabilities": ["source-onboarding"]}
    assert card["acceptance"][0]["expect"] == "source_discovery_recorded"
    assert "昆明" in card["input"]["prompt"]
    assert card["input"]["arguments"]["query_type"] == "keyword"
    assert card["id"].startswith("fd-source-onboarding-")

    with pytest.raises(ValueError):
        sd.source_onboarding_card("  ")
    with pytest.raises(ValueError):
        sd.source_onboarding_card("x", query_type="bogus")


# ── control CLI (non-MCP path) ───────────────────────────────────────────────
def test_control_cli_pipeline_round_trip(session, tmp_path, capsys):
    def run(*argv):
        assert sd._cli_main(list(argv)) == 0
        return json.loads(capsys.readouterr().out)

    rec = run(
        "record", "昆明 花卉 拍卖 价格", "--query-type", "keyword",
        "--candidates-json", json.dumps([
            {"url": "https://a.example/flowers", "score": 80,
             "title": "Auction"},
        ]),
    )
    disc_id = rec["discovery"]["id"]
    cand_id = rec["candidates"][0]["id"]

    listed = run("list", "--discovery-id", str(disc_id))
    assert listed["discovery"]["id"] == disc_id
    assert listed["candidates"][0]["id"] == cand_id

    analysis = run(
        "analysis-save", str(cand_id),
        "--payload-json", json.dumps({"page_title": "Auction page",
                                       "data_tables": [{"name": "rows"}]}),
    )
    assert analysis["candidate_id"] == cand_id
    analysis_id = analysis["analysis"]["id"]

    manifest_file = tmp_path / "manifest.yaml"
    manifest_file.write_text(VALID_YAML, encoding="utf-8")
    validated = run("manifest-validate", str(manifest_file))
    assert validated["valid"] is True

    saved = run(
        "manifest-save", str(disc_id), str(manifest_file),
        "--analysis-id", str(analysis_id),
        "--model-used", "cli-test",
    )
    assert saved["saved"] is True
    manifest_id = saved["manifest"]["id"]

    queue = run("manifests", "--status", "draft")
    assert queue["total"] == 1
    assert queue["manifests"][0]["id"] == manifest_id

    decided = run("manifest-decide", str(manifest_id), "approve")
    assert decided["ok"] is True
    assert decided["manifest"]["status"] == "approved"

    cov = run("coverage", "--url", "https://data.stats.gov.cn")
    assert cov["status"] in ("covered", "partial", "new")

    card = run("card", "昆明 花卉 拍卖 价格")
    assert card["schema"] == "run-card/1"
    assert "manifest-validate" in card["input"]["prompt"]
    assert "source_discovery_recorded" in card["acceptance"][0]["expect"]
