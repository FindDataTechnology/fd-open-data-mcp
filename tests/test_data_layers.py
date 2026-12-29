"""数据分层契约 v0 单测：不联网、不碰数据库（tmp_path 下自建 layers 存储）。"""
from __future__ import annotations

import asyncio
import hashlib
from datetime import date

import pytest

from fd_open_data_mcp.layers.contracts import (
    ConceptBinding,
    DatasetSpec,
    build_version,
    compute_version,
    make_capture,
    validate_spec,
)
from fd_open_data_mcp.layers.flower import (
    DATASET_ID,
    flower_spec,
    parse_article,
    parse_list_items,
)
from fd_open_data_mcp.layers.query import _freshness, query_concept
from fd_open_data_mcp.layers.stores import BindingStore, DatasetStore, RawStore

SAMPLE_LIST = """<html><body><div class="list"><ul>
<li class="clearfix"><a href="/c/2026-12-25/9001.shtml">斗南花卉市场2026年12月24日花卉价格信息</a><span>2026-12-25</span></li>
<li class="clearfix"><a href="/c/2026-12-24/9000.shtml">斗南花卉市场2026年12月23日花卉价格信息</a><span>2026-12-24</span></li>
<li class="clearfix"><a href="/c/2026-12-24/8999.shtml">农业农村局其他动态</a><span>2026-12-24</span></li>
</ul></div></body></html>"""

SAMPLE_ARTICLE = """<html><head>
<meta name="ArticleTitle" content="云南昆明斗南花卉市场2026年12月24日花卉价格信息">
<meta name="PubDate" content="2026-12-25 10:00">
</head><body>
<table>
<tr><td colspan="5">2026年12月24日 斗南花卉市场价格行情</td></tr>
<tr><th>品名</th><th>计量单位</th><th>最高价</th><th>最低价</th><th>均价</th></tr>
<tr><td>金鱼草</td><td>元/枝</td><td>1.15</td><td>0.94</td><td>1.05</td></tr>
<tr><td>红玫瑰（单头）</td><td>元/枝</td><td>0.35</td><td>-</td><td>0.27</td></tr>
<tr><td>洋桔梗</td><td>元/扎</td><td>18.00</td><td>9.00</td><td>13.5</td></tr>
</table>
</body></html>"""

META = {
    "url": "https://nyncj.km.gov.cn/c/2026-12-25/9001.shtml",
    "title": "斗南花卉市场2026年12月24日花卉价格信息",
    "publish_date": "2026-12-25",
}


def _sample_rows() -> list[dict]:
    return parse_article(SAMPLE_ARTICLE, META)


def _seed(root, rows=None, *, fetched_at="2026-12-26T01:55:00Z", built_at="2026-12-26T02:00:00Z"):
    raw = RawStore(root)
    ds = DatasetStore(root)
    spec = flower_spec()
    ds.save_spec(spec)
    body = b"<html>raw article bytes</html>"
    cap = make_capture(
        source_id="dounan-flower-price",
        run_id="run_test",
        url=META["url"],
        fetched_at=fetched_at,
        http_status=200,
        content_type="text/html; charset=utf-8",
        raw=body,
        encoding="utf-8",
    )
    raw.put_bytes(body)
    raw.put_capture(cap)
    ver = ds.build_and_save(spec, _sample_rows() if rows is None else rows,
                            capture_ids=[cap.capture_id], built_at=built_at)
    return raw, ds, cap, ver


# --------------------------------------------------------------------------
# L1 RawCapture
# --------------------------------------------------------------------------

def test_make_capture_is_content_addressed_and_deterministic():
    kw = dict(source_id="dounan-flower-price", run_id="run_1", url="https://example.test/a",
              http_status=200, content_type="text/html", raw=b"abc")
    a = make_capture(fetched_at="2026-12-26T01:00:00Z", **kw)
    b = make_capture(fetched_at="2026-12-26T01:00:00Z", **kw)
    assert a.capture_id == b.capture_id
    assert a.content_hash == hashlib.sha256(b"abc").hexdigest()
    assert a.bytes_ref == f"blobs/{a.content_hash[:2]}/{a.content_hash}"
    assert a.bytes_size == 3
    # 同内容不同时间：capture_id 不同，bytes_ref 相同（字节只存一份）
    c = make_capture(fetched_at="2026-12-26T02:00:00Z", **kw)
    assert c.capture_id != a.capture_id
    assert c.bytes_ref == a.bytes_ref


def test_raw_store_roundtrip(tmp_path):
    store = RawStore(tmp_path / "layers")
    raw = b"hello bytes"
    cap = make_capture(source_id="s1", run_id="r1", url="https://example.test/x",
                       fetched_at="2026-12-26T01:00:00Z", http_status=200,
                       content_type="text/html", raw=raw)
    ref = store.put_bytes(raw)
    store.put_capture(cap)
    assert ref == cap.bytes_ref
    assert store.read_bytes(cap) == raw
    got = store.get_capture("s1", cap.capture_id)
    assert got is not None and got.to_dict() == cap.to_dict()
    assert [c.capture_id for c in store.list_captures("s1")] == [cap.capture_id]
    assert store.get_capture("s1", "cap_missing") is None
    run = {"run_id": "r1", "source_id": "s1", "status": "success", "captures": [cap.capture_id]}
    store.save_run(run)
    assert store.read_run("s1", "r1") == run


# --------------------------------------------------------------------------
# L2 解析器
# --------------------------------------------------------------------------

def test_parse_list_items_only_price_articles():
    items = parse_list_items(SAMPLE_LIST)
    assert [i["url"] for i in items] == [
        "https://nyncj.km.gov.cn/c/2026-12-25/9001.shtml",
        "https://nyncj.km.gov.cn/c/2026-12-24/9000.shtml",
    ]
    assert items[0]["publish_date"] == "2026-12-25"
    assert items[0]["title"] == "斗南花卉市场2026年12月24日花卉价格信息"
    assert items[1]["url_date"] == "2026-12-24"


def test_parse_article_rows_and_missing_prices():
    rows = parse_article(SAMPLE_ARTICLE, META)
    assert len(rows) == 3
    r0 = rows[0]
    assert r0["price_date"] == "2026-12-24"  # 取自标题，不是发布日期
    assert r0["publish_date"] == "2026-12-25"
    assert (r0["item"], r0["unit"]) == ("金鱼草", "元/枝")
    assert (r0["price_high"], r0["price_low"], r0["price_avg"]) == (1.15, 0.94, 1.05)
    # 缺失报价记 None，不填 0
    assert rows[1]["price_low"] is None and rows[1]["price_avg"] == 0.27
    assert rows[2]["unit"] == "元/扎"
    # 表头不符整篇跳过
    bad = SAMPLE_ARTICLE.replace("<th>均价</th>", "<th>价格</th>")
    assert parse_article(bad, META) == []
    # 标题没有价格日期 -> 跳过
    assert parse_article(SAMPLE_ARTICLE, {**META, "title": "其他动态"}) == []


def test_parse_article_from_page_meta_alone():
    """不给 meta：正文页自身带 ArticleTitle / PubDate，L2 只读 raw 就能重放。"""
    rows = parse_article(SAMPLE_ARTICLE)
    assert len(rows) == 3
    assert rows[0]["price_date"] == "2026-12-24"
    assert rows[0]["publish_date"] == "2026-12-25"
    assert rows[0]["report_title"] == "云南昆明斗南花卉市场2026年12月24日花卉价格信息"


# --------------------------------------------------------------------------
# L2 DatasetSpec / DatasetVersion / 质量门
# --------------------------------------------------------------------------

def test_flower_spec_is_valid_and_dataset_id():
    spec = flower_spec()
    validate_spec(spec)
    assert spec.dataset_id == DATASET_ID == "dounan-flower-price.quotes"
    assert spec.period_field == "price_date"
    assert spec.spec_hash() == flower_spec().spec_hash()


def test_spec_validation_rejects_bad_specs():
    base = flower_spec()

    bad_kind = DatasetSpec.from_dict({**base.to_dict(), "quality": [{"id": "x", "kind": "nope"}]})
    with pytest.raises(ValueError):
        validate_spec(bad_kind)

    bad_grain = DatasetSpec.from_dict({**base.to_dict(), "grain": ["price_date", "no_such_col"]})
    with pytest.raises(ValueError):
        validate_spec(bad_grain)

    bad_id = DatasetSpec.from_dict({**base.to_dict(), "dataset_id": "NoDotHere"})
    with pytest.raises(ValueError):
        validate_spec(bad_id)

    bad_col = DatasetSpec.from_dict({**base.to_dict(), "quality": [
        {"id": "q", "kind": "column_not_null_ratio", "column": "missing_col"}]})
    with pytest.raises(ValueError):
        validate_spec(bad_col)


def test_build_version_is_deterministic_and_content_addressed():
    spec = flower_spec()
    rows = _sample_rows()
    v1 = build_version(spec, rows, capture_ids=["cap_a"], built_at="2026-12-26T02:00:00Z")
    assert v1.quality["ok"] is True
    assert v1.rows_count == 3
    assert v1.watermark == "2026-12-24"
    assert v1.coverage == {"min": "2026-12-24", "max": "2026-12-24"}
    assert v1.lineage == {"capture_ids": ["cap_a"], "parser": spec.parser}
    assert [c["kind"] for c in v1.quality["checks"]][:2] == ["grain_unique", "period_not_null"]

    # 行顺序变了 version 不变
    v2 = build_version(spec, list(reversed(rows)), capture_ids=["cap_a"])
    assert v2.version == v1.version == compute_version(rows, spec.grain)

    # 内容变了 version 才变
    changed = [dict(r) for r in rows]
    changed[0]["price_avg"] = 1.06
    v3 = build_version(spec, changed, capture_ids=["cap_a"])
    assert v3.version != v1.version


def test_bad_numeric_and_unknown_column_raise():
    spec = flower_spec()
    rows = _sample_rows()
    bad = [dict(rows[0], price_avg="abc")]
    with pytest.raises(ValueError):
        build_version(spec, bad, capture_ids=["cap_a"])
    extra = [dict(rows[0], not_a_column="x")]
    with pytest.raises(ValueError):
        build_version(spec, extra, capture_ids=["cap_a"])


def test_quality_failure_goes_to_isolation_not_latest(tmp_path):
    _, ds, _, v1 = _seed(tmp_path / "layers")
    assert v1.quality["ok"] is True
    assert ds.get_latest(DATASET_ID).version == v1.version

    spec = ds.load_spec(DATASET_ID)
    # 重复 grain 行 -> grain_unique 红
    rows = _sample_rows()
    dup = ds.build_and_save(spec, rows + [dict(rows[0])], capture_ids=["cap_b"], built_at="2026-12-26T03:00:00Z")
    assert dup.quality["ok"] is False
    failed_ids = [c["id"] for c in dup.quality["checks"] if not c["ok"]]
    assert "grain_unique" in failed_ids
    assert ds.get_latest(DATASET_ID).version == v1.version  # latest 不动
    assert set(ds.list_versions(DATASET_ID)) == {v1.version, dup.version}  # 失败版本留痕

    # 空行 -> rows_non_empty 红
    empty = ds.build_and_save(spec, [], capture_ids=["cap_c"])
    assert empty.quality["ok"] is False
    assert any(c["kind"] == "rows_non_empty" and not c["ok"] for c in empty.quality["checks"])
    assert ds.get_latest(DATASET_ID).version == v1.version


def test_watermark_regression_blocks_latest(tmp_path):
    _, ds, _, v1 = _seed(tmp_path / "layers")
    spec = ds.load_spec(DATASET_ID)
    older_rows = []
    for r in _sample_rows():
        older_rows.append(dict(r, price_date="2026-12-20"))
    reg = ds.build_and_save(spec, older_rows, capture_ids=["cap_old"], built_at="2026-12-26T04:00:00Z")
    assert reg.quality["ok"] is False
    wm = [c for c in reg.quality["checks"] if c["id"] == "watermark_regressed"][0]
    assert wm["ok"] is False and "2026-12-20" in wm["detail"]
    assert ds.get_latest(DATASET_ID).version == v1.version


def test_spec_and_version_roundtrip(tmp_path):
    _, ds, _, v = _seed(tmp_path / "layers")
    spec = ds.load_spec(DATASET_ID)
    assert spec is not None and spec.to_dict() == flower_spec().to_dict()
    again = ds.get_version(DATASET_ID, v.version)
    assert again is not None and again.to_dict() == v.to_dict()


# --------------------------------------------------------------------------
# L3 绑定 + 查询信封
# --------------------------------------------------------------------------

def test_query_envelope_and_reviewed_only_binding(tmp_path):
    root = tmp_path / "layers"
    raw, ds, cap, ver = _seed(root)
    bs = BindingStore(root)
    bs.put(ConceptBinding(concept="price.avg", dataset_id=DATASET_ID, column="price_avg",
                          confidence=1.0, provenance="pilot-hand", reviewed=True))
    bs.put(ConceptBinding(concept="price.high", dataset_id=DATASET_ID, column="price_high",
                          confidence=0.5, provenance="proposal:llm", reviewed=False))

    env = query_concept("price.avg", dataset_store=ds, binding_store=bs, raw_store=raw,
                        today=date(2026, 12, 26))
    assert env["concept"] == "price.avg"
    assert env["dataset_id"] == DATASET_ID and env["column"] == "price_avg"
    assert env["source_id"] == "dounan-flower-price"
    assert env["dataset_version"] == ver.version
    assert env["as_of"] == cap.fetched_at
    assert env["watermark"] == "2026-12-24"
    assert env["freshness"] == {"state": "fresh", "lag_days": 2, "slack_days": 4}
    assert len(env["rows"]) == 3
    # 行按 grain（price_date, item, unit）排序：洋 < 红 < 金（码点序）
    assert env["rows"][0] == {"period": "2026-12-24", "value": 13.5, "item": "洋桔梗", "unit": "元/扎"}
    assert env["rows"][-1] == {"period": "2026-12-24", "value": 1.05, "item": "金鱼草", "unit": "元/枝"}
    # 未 review 的绑定不进查询面
    with pytest.raises(KeyError):
        query_concept("price.high", dataset_store=ds, binding_store=bs, raw_store=raw)
    # 未知概念
    with pytest.raises(KeyError):
        query_concept("price.nope", dataset_store=ds, binding_store=bs, raw_store=raw)


def test_query_freshness_stale_and_unknown(tmp_path):
    root = tmp_path / "layers"
    raw, ds, _, ver = _seed(root)
    bs = BindingStore(root)
    bs.put(ConceptBinding(concept="price.avg", dataset_id=DATASET_ID, column="price_avg", reviewed=True))
    stale = query_concept("price.avg", dataset_store=ds, binding_store=bs, raw_store=raw,
                          today=date(2027, 1, 10))
    assert stale["freshness"]["state"] == "stale"
    assert stale["freshness"]["lag_days"] == 17
    # 没有 capture 记录时 as_of 退回 built_at
    no_raw = query_concept("price.avg", dataset_store=ds, binding_store=bs, raw_store=None,
                           today=date(2026, 12, 26))
    assert no_raw["as_of"] == ver.built_at
    # 无水位 -> unknown
    assert _freshness(type("V", (), {"watermark": None})(), 4, date(2026, 12, 26))["state"] == "unknown"


# --------------------------------------------------------------------------
# 增量 tick（本地回路单次执行体）：用桩 session 离线验证幂等与水位前进
# --------------------------------------------------------------------------

class _Resp:
    def __init__(self, status_code, content):
        self.status_code = status_code
        self.content = content
        self.encoding = "utf-8"
        self.headers = {"Content-Type": "text/html; charset=utf-8"}


class _StubSession:
    def __init__(self, pages):
        self.pages = pages
        self.calls: list[str] = []

    def get(self, url, **kwargs):
        self.calls.append(url)
        if url in self.pages:
            return _Resp(200, self.pages[url])
        return _Resp(404, b"")


TICK_INDEX = """<html><body><ul>
<li class="clearfix"><a href="/c/2026-12-25/9001.shtml">斗南花卉市场2026年12月24日花卉价格信息</a><span>2026-12-25</span></li>
</ul></body></html>"""

INDEX_URL = "https://nyncj.km.gov.cn/nygz/jgxq/index.shtml"
ARTICLE_URL = "https://nyncj.km.gov.cn/c/2026-12-25/9001.shtml"


def test_tick_incremental_loop_is_idempotent(tmp_path):
    from fd_open_data_mcp.layers.dounan_tick import tick

    root = tmp_path / "layers"
    pages = {INDEX_URL: TICK_INDEX.encode("utf-8"), ARTICLE_URL: SAMPLE_ARTICLE.encode("utf-8")}
    s1 = _StubSession(pages)
    r1 = tick(pages=1, root=root, session=s1, today=date(2026, 12, 26))
    assert r1["status"] == "success"
    assert r1["L1"]["new_article_captures"] == 1
    assert r1["L2"]["rows_count"] == 3 and r1["L2"]["watermark"] == "2026-12-24"
    assert r1["L2"]["quality_ok"] is True
    assert r1["L3"]["freshness"] == {"state": "fresh", "lag_days": 2, "slack_days": 4}
    assert s1.calls == [INDEX_URL, ARTICLE_URL]
    assert (root / "state" / "dounan-flower-price.json").exists()

    # 第二次 tick：没有新文章 -> 只抓列表页，不新抓文章，version 不变
    s2 = _StubSession(pages)
    r2 = tick(pages=1, root=root, session=s2, today=date(2026, 12, 26))
    assert r2["L1"]["new_article_captures"] == 0
    assert r2["L2"]["version"] == r1["L2"]["version"]
    assert s2.calls == [INDEX_URL]

    # 上游出现新一天的文章 -> 抓新文章，水位前进，行数累加
    new_article = SAMPLE_ARTICLE.replace("2026年12月24日", "2026年12月25日").replace(
        "2026-12-25 10:00", "2026-12-26 10:00")
    index2 = """<html><body><ul>
<li class="clearfix"><a href="/c/2026-12-26/9002.shtml">斗南花卉市场2026年12月25日花卉价格信息</a><span>2026-12-26</span></li>
</ul></body></html>"""
    new_url = "https://nyncj.km.gov.cn/c/2026-12-26/9002.shtml"
    s3 = _StubSession({INDEX_URL: index2.encode("utf-8"), new_url: new_article.encode("utf-8")})
    r3 = tick(pages=1, root=root, session=s3, today=date(2026, 12, 27))
    assert r3["L1"]["new_article_captures"] == 1
    assert r3["L2"]["watermark"] == "2026-12-25"
    assert r3["L2"]["rows_count"] == 6
    assert r3["L3"]["freshness"]["state"] == "fresh"

# --------------------------------------------------------------------------
# MCP 工具壳：dataset_query / dataset_health（只读本地 layers store）
# --------------------------------------------------------------------------

def _unwrap(result):
    sc = getattr(result, "structured_content", None)
    if sc is not None:
        return sc.get("result", sc)
    if isinstance(result, tuple):
        return result[1]
    return getattr(result, "data", result)


def test_layer_tools_registered_query_and_health(tmp_path, monkeypatch):
    root = tmp_path / "layers"
    raw, ds, cap, ver = _seed(root)
    BindingStore(root).put(ConceptBinding(
        concept="price.avg", dataset_id=DATASET_ID, column="price_avg", reviewed=True))
    monkeypatch.setenv("FD_LAYERS_ROOT", str(root))

    from _tool_support import server_face
    from fd_open_data_mcp.annotations import TOOL_ANNOTATIONS

    with server_face("ops") as srv:
        mcp = srv.mcp
        names = {t.name for t in asyncio.run(mcp.list_tools())}
        assert {"dataset_query", "dataset_health"} <= names
        for t in ("dataset_query", "dataset_health"):
            hints = TOOL_ANNOTATIONS[t]
            assert hints["readOnlyHint"] is True and hints["destructiveHint"] is False

        env = _unwrap(asyncio.run(mcp.call_tool("dataset_query", {"concept": "price.avg"})))
        assert env["concept"] == "price.avg" and env["dataset_version"] == ver.version
        assert env["watermark"] == "2026-12-24" and env["as_of"] == cap.fetched_at
        assert env["freshness"]["slack_days"] == 4 and len(env["rows"]) == 3

        health = _unwrap(asyncio.run(mcp.call_tool("dataset_health", {})))
        assert health["schema"] == "data-layers-health/v0"
        by = {d["dataset_id"]: d for d in health["datasets"]}
        assert by[DATASET_ID]["state"] == "ok" and by[DATASET_ID]["version"] == ver.version
        assert by[DATASET_ID]["quality"] == {"ok": True, "failed": []}
        assert by[DATASET_ID]["rows_count"] == 3 and by[DATASET_ID]["lineage_captures"] == 1

        one = _unwrap(asyncio.run(mcp.call_tool("dataset_health", {"dataset_id": DATASET_ID})))
        assert [d["dataset_id"] for d in one["datasets"]] == [DATASET_ID]

    # 未绑定 concept / 不存在 dataset：显式报错，不返回空序列
    with pytest.raises(Exception):
        asyncio.run(mcp.call_tool("dataset_query", {"concept": "price.nope"}))
    with pytest.raises(Exception):
        asyncio.run(mcp.call_tool("dataset_health", {"dataset_id": "no.such"}))
