"""W4 记忆（fd-memory）+ 口径约定 + 指标/事件。

- ``memory_client``：POST /pages、GET /digest（MockTransport，不出网）。
- ``conventions``：记一条 → 下次 ``query_concept`` 生效（prefer_dataset / round / note），
  同一条重放不追加；永忆镜像失败不拦本地记录（degrade open）。
- ``metrics``：counter/observe → Prometheus 文本；事件 JSONL 账本；AuthzMiddleware 记账。
"""
from __future__ import annotations

import asyncio
import json
from datetime import date

import pytest

from fd_open_data_mcp import metrics as M
from fd_open_data_mcp.conventions import (
    ConventionStore,
    apply_rows,
    select_binding,
)
from fd_open_data_mcp.memory_client import (
    MemoryClient,
    MemoryConfig,
    MemoryUnavailable,
    config_from_env,
)


# ── memory_client ───────────────────────────────────────────────────────────
def _mock_memory(handler):
    import httpx

    return httpx.MockTransport(handler)


def test_config_from_env_requires_url_and_token():
    assert config_from_env({}) is None
    assert config_from_env({"FD_MEMORY_URL": "http://127.0.0.1:8787"}) is None
    cfg = config_from_env({"FD_MEMORY_URL": "http://127.0.0.1:8787/", "FD_MEMORY_TOKEN": "t"})
    assert cfg.url == "http://127.0.0.1:8787" and cfg.project == "fd-open-data"
    assert cfg.timeout_ms == 5000
    cfg2 = config_from_env({"FD_MEMORY_URL": "http://x", "FD_MEMORY_TOKEN": "t",
                            "FD_MEMORY_PROJECT": "team-a", "FD_MEMORY_TIMEOUT_MS": "1500"})
    assert cfg2.project == "team-a" and cfg2.timeout_ms == 1500
    # 坏 timeout 退回默认
    assert config_from_env({"FD_MEMORY_URL": "http://x", "FD_MEMORY_TOKEN": "t",
                            "FD_MEMORY_TIMEOUT_MS": "abc"}).timeout_ms == 5000


def test_memory_client_write_page_and_digest_contract():
    import httpx

    seen = {}

    def handler(req):
        seen[req.method] = req
        if req.method == "POST":
            seen["body"] = json.loads(req.content)
            return httpx.Response(200, json={"ok": True, "id": "pg_1"})
        return httpx.Response(200, json={"digest": "【摘要】……"})

    client = MemoryClient(MemoryConfig(url="http://mem.test", token="tok"), transport=_mock_memory(handler))
    out = client.write_page("口径约定 price.avg", "note: 均价取均价列", metadata={"kind": "convention"})
    assert out["ok"] is True
    assert seen["POST"].url.path == "/pages"
    assert seen["POST"].headers["authorization"] == "Bearer tok"
    assert seen["body"]["project"] == "fd-open-data"
    assert seen["body"]["title"] == "口径约定 price.avg"
    assert seen["body"]["metadata"] == {"kind": "convention"}

    text = client.digest("price.avg", k=3, budget=600)
    assert text == "【摘要】……"
    assert seen["GET"].url.path == "/digest"
    assert dict(seen["GET"].url.params) == {"project": "fd-open-data", "q": "price.avg", "k": "3", "budget": "600"}
    assert seen["GET"].headers["authorization"] == "Bearer tok"


def test_memory_client_raises_unavailable_on_http_error_and_network_error():
    import httpx

    def err(req):
        return httpx.Response(503, text="down")

    client = MemoryClient(MemoryConfig(url="http://mem.test", token="tok"), transport=_mock_memory(err))
    with pytest.raises(MemoryUnavailable):
        client.write_page("t", "b")
    with pytest.raises(MemoryUnavailable):
        client.digest()

    def boom(req):
        raise httpx.ConnectError("refused")

    client2 = MemoryClient(MemoryConfig(url="http://mem.test", token="tok"), transport=_mock_memory(boom))
    with pytest.raises(MemoryUnavailable):
        client2.write_page("t", "b")


# ── conventions ─────────────────────────────────────────────────────────────
def test_convention_record_validates_kind_and_params(tmp_path):
    store = ConventionStore(path=tmp_path / "conventions.jsonl", memory=object())
    with pytest.raises(ValueError):
        store.record("c", "n", kind="nope")
    with pytest.raises(ValueError):
        store.record("c", "", kind="note")
    with pytest.raises(ValueError):
        store.record("c", "n", kind="prefer_dataset", params={})
    with pytest.raises(ValueError):
        store.record("c", "n", kind="round", params={"digits": True})
    with pytest.raises(ValueError):
        store.record("  ", "n")
    assert store.list() == []


def test_convention_is_latest_wins_and_idempotent_on_replay(tmp_path):
    path = tmp_path / "conventions.jsonl"
    store = ConventionStore(path=path, memory=object())  # object() → 镜像会失败但不拦
    first = store.record("price.avg", "均价取均价列", source_ref="doc:1")
    assert first["kind"] == "note" and first["id"].startswith("cv_")
    assert first["memory"]["ok"] is False  # 没配置/坏 client：degrade open

    again = store.record("price.avg", "均价取均价列", source_ref="doc:1")
    assert again.get("unchanged") is True and again["id"] == first["id"]
    assert len(path.read_text(encoding="utf-8").splitlines()) == 1  # 重放不追加

    second = store.record("price.avg", "改用 round", kind="round", params={"digits": 1})
    assert second["id"] != first["id"]
    assert store.get("price.avg")["kind"] == "round"
    assert [c["concept"] for c in store.list()] == ["price.avg"]
    assert len(path.read_text(encoding="utf-8").splitlines()) == 2


def test_convention_mirrors_to_memory_when_configured(tmp_path):
    import httpx

    posts = []

    def handler(req):
        posts.append(json.loads(req.content))
        return httpx.Response(200, json={"ok": True})

    client = MemoryClient(MemoryConfig(url="http://mem.test", token="tok"), transport=_mock_memory(handler))
    store = ConventionStore(path=tmp_path / "conventions.jsonl", memory=client)
    rec = store.record("price.avg", "均价取均价列", source_ref="doc:1")
    assert rec["memory"]["ok"] is True
    assert len(posts) == 1 and posts[0]["title"] == "口径约定 price.avg"
    assert "note: 均价取均价列" in posts[0]["body"]
    assert posts[0]["metadata"]["kind"] == "convention"


def test_select_binding_and_apply_rows():
    from types import SimpleNamespace

    bs = [SimpleNamespace(dataset_id="ds.a"), SimpleNamespace(dataset_id="ds.b")]
    assert select_binding(None, bs) == (0, False, None)
    conv = {"kind": "prefer_dataset", "params": {"dataset_id": "ds.b"}}
    assert select_binding(conv, bs) == (1, True, None)
    missing = {"kind": "prefer_dataset", "params": {"dataset_id": "ds.zzz"}}
    assert select_binding(missing, bs) == (0, False, "dataset_not_bound")
    rows = [{"value": 1.2345}, {"value": None}, {"value": "x"}]
    out, applied, reason = apply_rows({"kind": "round", "params": {"digits": 2}}, rows)
    assert applied is True and out[0]["value"] == 1.23 and out[1]["value"] is None and out[2]["value"] == "x"
    note = {"kind": "note"}
    out2, applied2, reason2 = apply_rows(note, rows)
    assert out2 is rows and applied2 is False and reason2 == "advisory"


def test_query_concept_applies_recorded_conventions(tmp_path):
    from test_bench_verdict import _seed

    from fd_open_data_mcp.layers.contracts import ConceptBinding
    from fd_open_data_mcp.layers.flower import DATASET_ID
    from fd_open_data_mcp.layers.query import query_concept
    from fd_open_data_mcp.layers.stores import BindingStore

    root = tmp_path / "layers"
    raw, ds, cap, ver = _seed(root)
    bs = BindingStore(root)
    bs.put(ConceptBinding(concept="price.avg", dataset_id=DATASET_ID, column="price_avg",
                          confidence=1.0, provenance="pilot-hand", reviewed=True))
    store = ConventionStore(path=tmp_path / "conventions.jsonl", memory=object())

    # 没有约定：信封 conventions 为空
    env0 = query_concept("price.avg", dataset_store=ds, binding_store=bs, raw_store=raw,
                         today=date(2026, 12, 26), conventions=store)
    assert env0["conventions"] == []
    assert env0["rows"][0]["value"] == 13.5

    # 记一条 round → 下次取数四舍五入到 0 位
    store.record("price.avg", "报表只保留整数", kind="round", params={"digits": 0})
    env1 = query_concept("price.avg", dataset_store=ds, binding_store=bs, raw_store=raw,
                         today=date(2026, 12, 26), conventions=store)
    c = env1["conventions"][0]
    assert c["kind"] == "round" and c["applied"] is True and c["note"] == "报表只保留整数"
    assert env1["rows"][0]["value"] == 14.0  # 13.5 → 14.0（银行家舍入：round(13.5)=14? 见下）
    assert env1["rows"][-1]["value"] == 1.0  # 1.05 → 1.0

    # 记一条 prefer_dataset 指向没绑定的 dataset → 不生效但写明原因
    store.record("price.avg", "改用其它数据集", kind="prefer_dataset",
                 params={"dataset_id": "other.dataset"})
    env2 = query_concept("price.avg", dataset_store=ds, binding_store=bs, raw_store=raw,
                         today=date(2026, 12, 26), conventions=store)
    c2 = env2["conventions"][0]
    assert c2["kind"] == "prefer_dataset" and c2["applied"] is False
    assert c2["reason"] == "dataset_not_bound"
    assert env2["dataset_id"] == DATASET_ID

    # 记一条 note → advisory 回显，不改数
    store.record("price.avg", "口径说明：均价是当日批发均价")
    env3 = query_concept("price.avg", dataset_store=ds, binding_store=bs, raw_store=raw,
                         today=date(2026, 12, 26), conventions=store)
    c3 = env3["conventions"][0]
    assert c3["kind"] == "note" and c3["applied"] is False and c3["reason"] == "advisory"


def test_convention_record_tool_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("FD_CONVENTIONS_LEDGER", str(tmp_path / "conventions.jsonl"))
    monkeypatch.delenv("FD_MEMORY_URL", raising=False)
    monkeypatch.delenv("FD_MEMORY_TOKEN", raising=False)
    from _tool_support import server_face

    with server_face("ops") as srv:
        mcp = srv.mcp
        res = asyncio.run(mcp.call_tool("convention_record", {
            "concept": "price.avg", "note": "均价取均价列", "source_ref": "doc:1"}))
        sc = getattr(res, "structured_content", None)
        out = sc.get("result", sc) if sc is not None else getattr(res, "data", res)
        assert out["record"]["kind"] == "note" and out["record"]["memory"]["ok"] is False
        assert out["conventions"][0]["concept"] == "price.avg"
        # 重放幂等
        res2 = asyncio.run(mcp.call_tool("convention_record", {
            "concept": "price.avg", "note": "均价取均价列", "source_ref": "doc:1"}))
        sc2 = getattr(res2, "structured_content", None)
        out2 = sc2.get("result", sc2) if sc2 is not None else getattr(res2, "data", res2)
        assert out2["record"].get("unchanged") is True


# ── metrics / events ────────────────────────────────────────────────────────
def test_metrics_registry_renders_prometheus_text():
    M.reset()
    M.counter("fd_open_data_mcp_tool_calls_total", {"tool": "dataset_query", "outcome": "ok"}, 2)
    M.counter("fd_open_data_mcp_tool_calls_total", {"tool": "dataset_query", "outcome": "ok"}, 1)
    M.record_tool_call("crawl_request", "denied")
    M.observe("fd_open_data_mcp_tool_duration_seconds", {"tool": "dataset_query"}, 0.25)
    M.observe("fd_open_data_mcp_tool_duration_seconds", {"tool": "dataset_query"}, 0.75)
    text = M.render_prometheus()
    assert "# TYPE fd_open_data_mcp_tool_calls_total counter" in text
    assert 'fd_open_data_mcp_tool_calls_total{outcome="ok",tool="dataset_query"} 3' in text
    assert 'fd_open_data_mcp_tool_calls_total{outcome="denied",tool="crawl_request"} 1' in text
    assert 'fd_open_data_mcp_tool_duration_seconds_sum{tool="dataset_query"} 1' in text
    assert 'fd_open_data_mcp_tool_duration_seconds_count{tool="dataset_query"} 2' in text
    snap = M.snapshot()
    assert snap["fd_open_data_mcp_tool_calls_total"]["series"]["outcome=ok&tool=dataset_query"] == 3.0
    M.reset()


def test_emit_event_appends_jsonl_ledger(tmp_path):
    ledger = tmp_path / "events.jsonl"
    rec = M.emit_event("crawl.run", ledger=ledger, task_id=7, status="delivered")
    assert rec["event"] == "crawl.run" and rec["task_id"] == 7 and rec["ts"].endswith("Z")
    M.emit_event("bench.verdict", ledger=ledger, dataset_id="a.b", outcome="pass")
    lines = [json.loads(x) for x in ledger.read_text(encoding="utf-8").splitlines()]
    assert [x["event"] for x in lines] == ["crawl.run", "bench.verdict"]
    assert M.read_events(ledger=ledger, limit=1)[0]["event"] == "bench.verdict"
    assert M.read_events(ledger=tmp_path / "missing.jsonl") == []


def test_authz_middleware_counts_tool_calls_ok_and_denied():
    from fd_open_data_mcp import authz
    from fd_open_data_mcp.authz import AuthzMiddleware, Grant

    M.reset()
    mw = AuthzMiddleware()

    class _Ctx:
        class message:
            name = "dataset_query"

    async def call_next(_ctx):
        return {"ok": True}

    asyncio.run(mw.on_call_tool(_Ctx, call_next))
    text = M.render_prometheus()
    assert 'fd_open_data_mcp_tool_calls_total{outcome="ok",tool="dataset_query"} 1' in text
    assert 'fd_open_data_mcp_tool_duration_seconds_count{tool="dataset_query"} 1' in text

    # 被拒（无本地 grant 的只读请求：直接构造一个没有 scopes 的 grant → 应被拒）
    deny_grant = Grant(sub="s", scopes=frozenset())

    from contextlib import contextmanager

    @contextmanager
    def fake_grant():
        yield deny_grant

    orig = authz.current_request_grant
    authz.current_request_grant = lambda: deny_grant
    try:
        from fastmcp.exceptions import ToolError

        with pytest.raises(ToolError):
            asyncio.run(mw.on_call_tool(_Ctx, call_next))
    finally:
        authz.current_request_grant = orig
    text2 = M.render_prometheus()
    assert 'fd_open_data_mcp_tool_calls_total{outcome="denied",tool="dataset_query"} 1' in text2
    M.reset()