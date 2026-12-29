"""知验台数据域（ai-native-substrate W2）单测：ruler → verdict → 账本 → trust → machine 面上报。

不联网（http_post 注入）、不碰数据库（tmp_path 下自建 layers 存储）。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import date, timedelta

import pytest

from fd_open_data_mcp.bench import verdict as V
from fd_open_data_mcp.bench.client import (
    ENV_BENCH_DOMAIN,
    ENV_BENCH_RULING_PATH,
    ENV_BENCH_TOKEN,
    ENV_BENCH_URL,
    BenchConfig,
    BenchMachineClient,
    bench_config_from_env,
    verdict_to_machine_payload,
)
from fd_open_data_mcp.bench.verdict import (
    GATES,
    OUTCOMES,
    Ruler,
    VerdictLedger,
    evaluate_dataset,
    get_ruler,
    load_rulers,
    record_verdict,
    trust_block,
    verdict_summary,
)
from fd_open_data_mcp.layers.contracts import ConceptBinding, make_capture
from fd_open_data_mcp.layers.health import health_one
from fd_open_data_mcp.layers.flower import DATASET_ID, flower_spec, parse_article
from fd_open_data_mcp.layers.query import query_concept
from fd_open_data_mcp.layers.stores import BindingStore, DatasetStore, RawStore

# ── 夹具：一份通过质量门的 dataset（与 tests/test_data_layers.py 的 seed 同形）──
# 日期按运行当天生成，避免 freshness 断言随墙上时钟漂移。


def _article_for(day: date) -> tuple[str, dict]:
    day_cn = f"{day.year}年{day.month}月{day.day}日"
    pub = (day + timedelta(days=1)).isoformat()
    article = f"""<html><head>
<meta name="ArticleTitle" content="云南昆明斗南花卉市场{day_cn}花卉价格信息">
<meta name="PubDate" content="{pub} 10:00">
</head><body>
<table>
<tr><td colspan="5">{day_cn} 斗南花卉市场价格行情</td></tr>
<tr><th>品名</th><th>计量单位</th><th>最高价</th><th>最低价</th><th>均价</th></tr>
<tr><td>金鱼草</td><td>元/枝</td><td>1.15</td><td>0.94</td><td>1.05</td></tr>
<tr><td>红玫瑰（单头）</td><td>元/枝</td><td>0.35</td><td>-</td><td>0.27</td></tr>
<tr><td>洋桔梗</td><td>元/扎</td><td>18.00</td><td>9.00</td><td>13.5</td></tr>
</table>
</body></html>"""
    meta = {
        "url": f"https://nyncj.km.gov.cn/c/{pub}/9001.shtml",
        "title": f"斗南花卉市场{day_cn}花卉价格信息",
        "publish_date": pub,
    }
    return article, meta


def _seed(root):
    raw = RawStore(root)
    ds = DatasetStore(root)
    spec = flower_spec()
    ds.save_spec(spec)
    today = date.today()
    day = today - timedelta(days=1)
    article, meta = _article_for(day)
    body = b"<html>raw article bytes</html>"
    stamp = f"{today.isoformat()}T01:55:00Z"
    cap = make_capture(
        source_id="dounan-flower-price", run_id="run_test", url=meta["url"],
        fetched_at=stamp, http_status=200,
        content_type="text/html; charset=utf-8", raw=body, encoding="utf-8",
    )
    raw.put_bytes(body)
    raw.put_capture(cap)
    rows = parse_article(article, meta)
    ver = ds.build_and_save(spec, rows, capture_ids=[cap.capture_id],
                            built_at=f"{today.isoformat()}T02:00:00Z")
    return raw, ds, cap, ver


def _health_ok(**over) -> dict:
    h = {
        "dataset_id": "dounan-flower-price.quotes",
        "state": "ok",
        "version": "v-abc",
        "rows_count": 3,
        "watermark": "2026-12-24",
        "coverage": {"min": "2026-12-24", "max": "2026-12-24"},
        "quality": {"ok": True, "failed": []},
        "freshness": {"state": "fresh", "lag_days": 2, "slack_days": 4},
        "as_of": "2026-12-26T01:55:00Z",
        "built_at": "2026-12-26T02:00:00Z",
        "versions_total": 2,
        "lineage_captures": 1,
    }
    h.update(over)
    return h


# ── 尺子 ─────────────────────────────────────────────────────────────────────


def test_load_rulers_and_canonical_digest():
    rulers = load_rulers()
    assert set(rulers) == {"dataset.default", "dataset.strict"}
    default = rulers["dataset.default"]
    assert [c["id"] for c in default.criteria] == [
        "state_ok", "quality_gate", "freshness", "rows_nonempty", "lineage_present",
    ]

    # digest 按 bench 同形 payload 的 canonical JSON（sort_keys, 无空格, utf-8）算 sha256
    payload = {
        "name": default.key,
        "criteria": [
            {"id": c["id"], "title": c["title"], "guidance": c["guidance"]} for c in default.criteria
        ],
    }
    canon = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    assert default.digest == hashlib.sha256(canon.encode("utf-8")).hexdigest()
    assert default.digest == V.ruler_digest(default)
    # guidance 就是 check 的规范 JSON（改参数 → digest 必变）
    assert default.criteria[0]["guidance"] == '{"kind":"state_ok"}'

    strict = rulers["dataset.strict"]
    assert strict.extends == "dataset.default"
    assert [c["id"] for c in strict.criteria][-2:] == ["coverage_floor", "zero_failed_checks"]
    assert len(strict.criteria) == len(default.criteria) + 2
    assert strict.digest != default.digest


def test_ruler_digest_changes_when_a_criterion_changes():
    r = get_ruler("dataset.default")
    tweaked = Ruler(
        key=r.key, title=r.title, extends=r.extends,
        criteria=tuple(
            {**c, "check": {"kind": "rows_min", "min": 5}, "guidance": '{"kind":"rows_min","min":5}'}
            if c["id"] == "rows_nonempty" else c
            for c in r.criteria
        ),
    )
    assert tweaked.digest != r.digest


def test_load_rulers_rejects_bad_docs(tmp_path):
    bad = tmp_path / "rulers.yaml"
    bad.write_text("schema: nope\nrulers: []\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_rulers(bad)
    bad.write_text(
        "schema: fd-data-rulers/v1\nrulers:\n  - key: a\n    criteria:\n"
        "      - {id: x, title: X, check: {kind: state_ok}}\n  - key: b\n    extends: a\n",
        encoding="utf-8",
    )
    ok = load_rulers(bad)
    assert ok["b"].key == "b" and len(ok["b"].criteria) == 1


def test_get_ruler_env_override(monkeypatch):
    assert get_ruler().key == "dataset.default"
    monkeypatch.setenv(V.ENV_RULER, "dataset.strict")
    assert get_ruler().key == "dataset.strict"
    with pytest.raises(KeyError):
        get_ruler("no.such")


# ── 判定 ─────────────────────────────────────────────────────────────────────


def test_evaluate_dataset_pass():
    v = evaluate_dataset(_health_ok(), get_ruler("dataset.default"))
    assert v["schema"] == "fd-data-verdict/v1"
    assert v["subject_kind"] == "dataset"
    assert v["subject_key"] == "dounan-flower-price.quotes"
    assert v["subject_version"] == "v-abc"
    assert v["ruler_kind"] == "rubric" and v["ruler_key"] == "dataset.default"
    assert v["ruler_digest"] == get_ruler("dataset.default").digest
    assert v["gate"] == "all-pass"
    assert v["outcome"] == "pass" and v["outcome"] in OUTCOMES
    assert v["gate"] in GATES
    crit = {c["id"]: c for c in v["evidence"]["criteria"]}
    assert all(c["ok"] is True for c in crit.values())
    assert "lag_days=2" in crit["freshness"]["detail"]
    assert v["evidence"]["snapshot"]["version"] == "v-abc"
    assert v["as_of"].endswith("Z")


def test_evaluate_dataset_fail_on_stale_freshness():
    v = evaluate_dataset(
        _health_ok(freshness={"state": "stale", "lag_days": 9, "slack_days": 4}),
        get_ruler("dataset.default"),
    )
    assert v["outcome"] == "fail"
    crit = {c["id"]: c for c in v["evidence"]["criteria"]}
    assert crit["freshness"]["ok"] is False
    assert crit["state_ok"]["ok"] is True


def test_evaluate_dataset_inconclusive_when_cannot_judge():
    v = evaluate_dataset(
        _health_ok(freshness={"state": "unknown", "lag_days": None, "slack_days": 4}),
        get_ruler("dataset.default"),
    )
    assert v["outcome"] == "inconclusive"
    crit = {c["id"]: c for c in v["evidence"]["criteria"]}
    assert crit["freshness"]["ok"] is None
    assert not any(c["ok"] is False for c in crit.values())


def test_evaluate_dataset_no_passing_version_fails():
    health = {"dataset_id": "dounan-flower-price.quotes", "state": "no_passing_version",
              "has_spec": True, "versions_total": 1}
    v = evaluate_dataset(health, get_ruler("dataset.default"))
    assert v["outcome"] == "fail"
    assert v["subject_version"] == "none"
    crit = {c["id"]: c for c in v["evidence"]["criteria"]}
    assert crit["state_ok"]["ok"] is False


def test_unknown_check_kind_is_fail_closed():
    ruler = Ruler(key="r.x", title="x", criteria=(
        {"id": "weird", "title": "weird", "check": {"kind": "not_implemented"}, "guidance": "{}"},
    ))
    v = evaluate_dataset(_health_ok(), ruler)
    assert v["outcome"] == "inconclusive"
    assert v["evidence"]["criteria"][0]["ok"] is None
    assert "fail-closed" in v["evidence"]["criteria"][0]["detail"]


def test_evaluate_dataset_validates_gate_and_subject():
    r = get_ruler("dataset.default")
    with pytest.raises(ValueError):
        evaluate_dataset(_health_ok(), r, gate="no-worse")
    with pytest.raises(ValueError):
        evaluate_dataset({"state": "ok"}, r)


# ── 账本 ─────────────────────────────────────────────────────────────────────


def test_ledger_append_list_latest_and_tolerates_bad_lines(tmp_path):
    ledger = VerdictLedger(path=tmp_path / "verdicts.jsonl")
    assert ledger.list() == [] and ledger.latest("a.b") is None

    ruler = get_ruler("dataset.default")
    v1 = evaluate_dataset(_health_ok(dataset_id="a.b", version="v1"), ruler)
    v2 = evaluate_dataset(_health_ok(dataset_id="a.b", version="v2"), ruler)
    v3 = evaluate_dataset(_health_ok(dataset_id="c.d", version="v1"), ruler)
    for v in (v1, v2, v3):
        ledger.append(v)
    with ledger.path.open("a", encoding="utf-8") as fh:
        fh.write("{half line\n\n")

    assert len(ledger.list()) == 3
    assert [r["subject_version"] for r in ledger.list("a.b")] == ["v1", "v2"]
    assert ledger.latest("a.b")["subject_version"] == "v2"
    assert ledger.latest("c.d")["subject_key"] == "c.d"
    assert ledger.latest("no.such") is None
    assert ledger.list(limit=1)[0]["subject_key"] == "c.d"


def test_ledger_env_override(tmp_path, monkeypatch):
    p = tmp_path / "custom" / "ledger.jsonl"
    monkeypatch.setenv(V.ENV_LEDGER, str(p))
    ledger = VerdictLedger(root=tmp_path / "root")
    assert ledger.path == p


def test_ledger_default_is_under_root(tmp_path):
    ledger = VerdictLedger(root=tmp_path)
    assert ledger.path == tmp_path / "verdicts.jsonl"


# ── trust / verdict 摘要 ────────────────────────────────────────────────────


def test_trust_block_unverified_without_verdict(tmp_path):
    t = trust_block("a.b", "v1", VerdictLedger(root=tmp_path))
    assert t["verdict"] == "unverified"
    assert t["ruler_key"] is None and t["criteria"] is None


def test_trust_block_pass_and_stale(tmp_path):
    ledger = VerdictLedger(root=tmp_path)
    ruler = get_ruler("dataset.default")
    ledger.append(evaluate_dataset(_health_ok(dataset_id="a.b", version="v2"), ruler))

    t = trust_block("a.b", "v2", ledger)
    assert t["verdict"] == "pass" and t["outcome"] == "pass"
    assert t["evaluated_version"] == "v2"
    assert t["ruler_key"] == "dataset.default" and t["ruler_digest"] == ruler.digest
    assert t["criteria"] == {"passed": 5, "failed": [], "inconclusive": [], "total": 5}

    stale = trust_block("a.b", "v3", ledger)
    assert stale["verdict"] == "stale" and stale["outcome"] == "pass"
    assert stale["evaluated_version"] == "v2"


def test_verdict_summary_none_and_with_verdict(tmp_path):
    ledger = VerdictLedger(root=tmp_path)
    assert verdict_summary("a.b", "v1", ledger) is None
    ledger.append(evaluate_dataset(_health_ok(dataset_id="a.b", version="v1"), get_ruler()))
    s = verdict_summary("a.b", "v1", ledger)
    assert s["outcome"] == "pass" and s["matches_current_version"] is True
    assert verdict_summary("a.b", "v2", ledger)["matches_current_version"] is False


# ── 信封 / health 集成 ──────────────────────────────────────────────────────


def test_query_envelope_carries_trust_and_health_carries_verdict(tmp_path):
    root = tmp_path / "layers"
    raw, ds, cap, ver = _seed(root)
    bs = BindingStore(root)
    bs.put(ConceptBinding(concept="price.avg", dataset_id=DATASET_ID, column="price_avg",
                          confidence=1.0, provenance="pilot-hand", reviewed=True))

    env = query_concept("price.avg", dataset_store=ds, binding_store=bs, raw_store=raw,
                        today=date.today())
    assert env["trust"]["verdict"] == "unverified"  # 没判定 → 不假装可信

    health = health_one(ds, raw, DATASET_ID, date.today())
    assert health["freshness"]["state"] == "fresh"
    res = record_verdict(health, ledger=VerdictLedger(root=root), report=False)
    assert res["verdict"]["outcome"] == "pass"
    assert res["delivery"] == {"reported": False, "reason": "report_disabled"}

    env2 = query_concept("price.avg", dataset_store=ds, binding_store=bs, raw_store=raw,
                         today=date.today())
    assert env2["trust"]["verdict"] == "pass"
    assert env2["trust"]["evaluated_version"] == ver.version
    assert env2["trust"]["criteria"]["failed"] == []

    from fd_open_data_mcp.layer_tools import HEALTH_SCHEMA

    assert HEALTH_SCHEMA == "data-layers-health/v0"


def test_dataset_health_tool_exposes_verdict(tmp_path, monkeypatch):
    root = tmp_path / "layers"
    raw, ds, cap, ver = _seed(root)
    BindingStore(root).put(ConceptBinding(
        concept="price.avg", dataset_id=DATASET_ID, column="price_avg", reviewed=True))
    monkeypatch.setenv("FD_LAYERS_ROOT", str(root))

    from _tool_support import server_face

    def _unwrap(result):
        sc = getattr(result, "structured_content", None)
        if sc is not None:
            return sc.get("result", sc)
        return getattr(result, "data", result)

    with server_face("ops") as srv:
        mcp = srv.mcp
        health0 = _unwrap(asyncio.run(mcp.call_tool("dataset_health", {"dataset_id": DATASET_ID})))
        assert health0["datasets"][0]["verdict"] is None  # 未判定

        res = V.emit_dataset_verdicts(root=root, report=False)
        assert res["emitted"][0]["outcome"] == "pass"
        assert res["ledger_path"] == str(root / "verdicts.jsonl")

        health1 = _unwrap(asyncio.run(mcp.call_tool("dataset_health", {"dataset_id": DATASET_ID})))
        v = health1["datasets"][0]["verdict"]
        assert v["outcome"] == "pass" and v["matches_current_version"] is True
        assert v["ruler_key"] == "dataset.default"
        assert v["criteria"]["total"] >= 5

        env = _unwrap(asyncio.run(mcp.call_tool("dataset_query", {"concept": "price.avg"})))
        assert env["trust"]["verdict"] == "pass"


# ── bench machine 面客户端 ──────────────────────────────────────────────────


def _cfg(**over):
    base = dict(url="http://bench.test", domain="data", consumer_token="tok-secret",
                ruling_domain_path="data")
    base.update(over)
    return BenchConfig(**base)


def test_bench_config_from_env(monkeypatch):
    for k in (ENV_BENCH_URL, ENV_BENCH_DOMAIN, ENV_BENCH_TOKEN, ENV_BENCH_RULING_PATH):
        monkeypatch.delenv(k, raising=False)
    assert bench_config_from_env() is None
    monkeypatch.setenv(ENV_BENCH_URL, "http://bench.test/")
    monkeypatch.setenv(ENV_BENCH_DOMAIN, "data")
    assert bench_config_from_env() is None  # token 缺 → 未配置
    monkeypatch.setenv(ENV_BENCH_TOKEN, "tok")
    cfg = bench_config_from_env()
    assert cfg == BenchConfig(url="http://bench.test", domain="data", consumer_token="tok",
                              ruling_domain_path="data")
    monkeypatch.setenv(ENV_BENCH_RULING_PATH, "data/line")
    assert bench_config_from_env().ruling_domain_path == "data/line"


def test_report_verdict_posts_machine_face_shape():
    seen: dict = {}

    def fake_post(url, payload, headers):
        seen.update(url=url, payload=payload, headers=headers)
        return 200, {"verdict": {"run_id": 42}, "verdict_state": "landed", "created": True}

    client = BenchMachineClient(_cfg(), http_post=fake_post)
    verdict = evaluate_dataset(_health_ok(), get_ruler("dataset.default"))
    out = client.report_verdict(verdict)

    assert out["reported"] is True and out["status"] == 200 and out["verdict_run_id"] == 42
    assert seen["url"] == "http://bench.test/api/v1/distribution/data/verdicts"
    assert seen["headers"]["X-Consumer-Token"] == "tok-secret"
    assert seen["payload"] == {
        "subject_kind": "dataset",
        "subject_key": "dounan-flower-price.quotes",
        "subject_version": "v-abc",
        "ruler_kind": "rubric",
        "ruler_key": "dataset.default",
        "ruler_digest": verdict["ruler_digest"],
        "ruling_domain_path": "data",
        "gate": "all-pass",
        "outcome": "pass",
    }
    # 身份来自凭据，不从请求体里送
    assert "source" not in seen["payload"] and "submitted_by" not in seen["payload"]
    assert verdict_to_machine_payload(verdict, ruling_domain_path="x")["ruling_domain_path"] == "x"


def test_report_verdict_failures_never_raise():
    verdict = evaluate_dataset(_health_ok(), get_ruler("dataset.default"))

    refused = BenchMachineClient(_cfg(), http_post=lambda u, p, h: (422, {"detail": "尺子门"}))
    out = refused.report_verdict(verdict)
    assert out["reported"] is False and out["status"] == 422 and out["error"] == {"detail": "尺子门"}

    def boom(u, p, h):
        raise OSError("connection refused")

    out2 = BenchMachineClient(_cfg(), http_post=boom).report_verdict(verdict)
    assert out2["reported"] is False and "OSError" in out2["error"]


def test_record_verdict_reports_and_ledgers_even_on_refusal(tmp_path):
    posted = []

    def fake_post(url, payload, headers):
        posted.append(payload)
        return 422, {"detail": "尺子门：digest 不可见"}

    client = BenchMachineClient(_cfg(), http_post=fake_post)
    ledger = VerdictLedger(root=tmp_path)
    res = record_verdict(_health_ok(), ledger=ledger, client=client)

    assert res["verdict"]["outcome"] == "pass"
    assert res["delivery"]["reported"] is False and res["delivery"]["status"] == 422
    assert len(posted) == 1
    assert ledger.latest("dounan-flower-price.quotes")["outcome"] == "pass"  # 上报被拒也不丢本地账


def test_record_verdict_without_bench_env_reports_not_configured(tmp_path, monkeypatch):
    for k in (ENV_BENCH_URL, ENV_BENCH_DOMAIN, ENV_BENCH_TOKEN, ENV_BENCH_RULING_PATH):
        monkeypatch.delenv(k, raising=False)
    res = record_verdict(_health_ok(), ledger=VerdictLedger(root=tmp_path))
    assert res["delivery"] == {"reported": False, "reason": "bench_not_configured"}
    assert res["verdict"]["outcome"] == "pass"


def test_emit_dataset_verdicts_for_root(tmp_path):
    root = tmp_path / "layers"
    _seed(root)
    res = V.emit_dataset_verdicts(root=root, report=False)
    assert res["schema"] == "fd-data-verdict-emit/v1"
    assert res["ruler_key"] == "dataset.default"
    assert len(res["emitted"]) == 1
    e = res["emitted"][0]
    assert e["dataset_id"] == DATASET_ID and e["outcome"] == "pass"
    assert e["verdict"]["subject_version"] == e["subject_version"]
    assert (root / "verdicts.jsonl").exists()
    assert res["reported_to_bench"] == 0