"""自助爬虫（ai-native-substrate W3）：source_probe 侦查 + source_request 建任务。

离线可验（MockTransport 不出网）：
- 安全闸拒 → 零请求；robots 拒 → 不发页面请求；重定向到私网 → 拦。
- 好页面 → title/表格/字段候选 + suggested_extraction_spec（能过 validate_extraction_spec）。
- probe 台账每次一行（被拒也记）。
- source_request：probe → 取建议字段（不硬造）→ 落 CrawlTask，schedule 为「人话」。
"""
from __future__ import annotations

import asyncio
import json

import pytest

from fd_open_data_mcp.source_probe import analyze_html, probe_source, probe_ledger_path

PAGE = """<html><head><title>斗南花市日报</title></head><body>
<table class="quotes">
  <tr><th>品种</th><th>均价</th><th>涨跌</th></tr>
  <tr><td class="name">玫瑰</td><td class="price">12.5</td><td class="delta">+0.4</td></tr>
  <tr><td class="name">百合</td><td class="price">18.0</td><td class="delta">-0.2</td></tr>
</table>
<span class="ts">2026-12-26</span>
</body></html>"""


def _client(handler):
    import httpx

    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)


def _ok_handler(req):
    import httpx

    return httpx.Response(200, text=PAGE, headers={"content-type": "text/html"})


# ── analyze_html ────────────────────────────────────────────────────────────
def test_analyze_html_extracts_title_tables_and_field_candidates():
    out = analyze_html(PAGE)
    assert out["title"] == "斗南花市日报"
    assert len(out["tables"]) == 1
    table = out["tables"][0]
    assert table["headers"] == ["品种", "均价", "涨跌"]
    assert table["rows"] == 3 and table["cols"] == 3
    assert table["sample_rows"][0] == ["玫瑰", "12.5", "+0.4"]
    selectors = [c["selector"] for c in out["field_candidates"]]
    # 同计数（各 2 个）按 selector 字典序稳定排序
    assert selectors[:3] == ["td.delta", "td.name", "td.price"]
    assert out["field_candidates"][0]["count"] == 2
    # 建议字段：title + 候选，能过抽取规格校验
    from fd_open_data_mcp.user_target import validate_extraction_spec

    spec = out["suggested_extraction_spec"]
    assert spec[0] == {"name": "title", "selector": "title"}
    assert {"name": "name", "selector": "td.name"} in spec
    validate_extraction_spec(spec)


def test_analyze_html_bare_page_has_no_suggested_fields():
    out = analyze_html("<html><body><p>hello</p></body></html>")
    assert out["title"] is None
    assert out["suggested_extraction_spec"] == []
    assert out["field_candidates"] == []


# ── probe_source：安全闸 / robots / 重定向 / 台账 ────────────────────────────
def test_probe_blocks_private_target_with_zero_requests(tmp_path, monkeypatch):
    ledger = tmp_path / "probes.jsonl"
    monkeypatch.setenv("FD_SOURCE_PROBE_LEDGER", str(ledger))
    called = []

    def handler(req):  # 不该被调用
        called.append(str(req.url))
        return _ok_handler(req)

    out = probe_source("http://127.0.0.1/secret", client=_client(handler))
    assert out["ok"] is False and out["stage"] == "safety"
    assert out["reason"].startswith("ssrf")
    assert out["requests_sent"] == 0 and called == []
    lines = ledger.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["ok"] is False


def test_probe_good_page_returns_evidence_and_writes_ledger(tmp_path, monkeypatch):
    ledger = tmp_path / "probes.jsonl"
    monkeypatch.setenv("FD_SOURCE_PROBE_LEDGER", str(ledger))
    out = probe_source("http://8.8.8.8/list", client=_client(_ok_handler),
                       owner={"owner_kind": "internal", "owner_id": "team-a"})
    assert out["ok"] is True and out["stage"] == "ok"
    assert out["status_code"] == 200 and out["requests_sent"] == 1
    assert out["title"] == "斗南花市日报"
    assert out["tables"][0]["headers"] == ["品种", "均价", "涨跌"]
    assert out["needs_fields"] is False
    rec = json.loads(ledger.read_text(encoding="utf-8").splitlines()[0])
    assert rec["ok"] is True and rec["owner_kind"] == "internal" and rec["owner_id"] == "team-a"
    assert probe_ledger_path() == ledger


def test_probe_respects_robots_txt(tmp_path, monkeypatch):
    monkeypatch.setenv("FD_SOURCE_PROBE_LEDGER", str(tmp_path / "probes.jsonl"))

    def handler(req):
        import httpx

        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /private")
        return httpx.Response(200, text=PAGE)

    out = probe_source("http://8.8.8.8/private/list", client=_client(handler))
    assert out["ok"] is False and out["stage"] == "robots"
    assert out["requests_sent"] == 1


def test_probe_blocks_redirect_to_private_network(tmp_path, monkeypatch):
    monkeypatch.setenv("FD_SOURCE_PROBE_LEDGER", str(tmp_path / "probes.jsonl"))

    def handler(req):
        import httpx

        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.host == "8.8.8.8":
            return httpx.Response(302, headers={"location": "http://127.0.0.1/secret"})
        return httpx.Response(200, text="should not be fetched")

    out = probe_source("http://8.8.8.8/go", client=_client(handler))
    assert out["ok"] is False and out["stage"] == "redirect"
    assert out["reason"].startswith("ssrf")


def test_probe_bare_page_reports_needs_fields(tmp_path, monkeypatch):
    monkeypatch.setenv("FD_SOURCE_PROBE_LEDGER", str(tmp_path / "probes.jsonl"))

    def handler(req):
        import httpx

        return httpx.Response(200, text="<html><body><p>hi</p></body></html>")

    out = probe_source("http://8.8.8.8/bare", client=_client(handler))
    assert out["ok"] is True and out["needs_fields"] is True


def test_probe_rejects_bad_url_without_network(tmp_path, monkeypatch):
    monkeypatch.setenv("FD_SOURCE_PROBE_LEDGER", str(tmp_path / "probes.jsonl"))
    out = probe_source("file:///etc/passwd")
    assert out["ok"] is False and out["stage"] == "safety" and out["requests_sent"] == 0
    out2 = probe_source("")
    assert out2["ok"] is False and out2["reason"] == "no_url"


# ── MCP 工具：source_request ────────────────────────────────────────────────
def _unwrap(result):
    sc = getattr(result, "structured_content", None)
    if sc is not None:
        return sc.get("result", sc)
    if isinstance(result, tuple):
        return result[1]
    return getattr(result, "data", result)


def _call(name, args):
    from fd_open_data_mcp.server import mcp

    return _unwrap(asyncio.run(mcp.call_tool(name, args)))


GOOD_PROBE = {
    "ok": True, "stage": "ok", "url": "http://8.8.8.8/list", "final_url": "http://8.8.8.8/list",
    "status_code": 200, "title": "斗南花市日报",
    "tables": [{"index": 0, "rows": 3, "cols": 3, "headers": ["品种", "均价", "涨跌"], "sample_rows": []}],
    "field_candidates": [{"selector": "td.price", "tag": "td", "count": 2, "sample": "12.5"}],
    "suggested_extraction_spec": [{"name": "title", "selector": "title"},
                                  {"name": "price", "selector": "td.price"}],
    "needs_fields": False,
}


def _allow_owner(monkeypatch, tmp_path):
    monkeypatch.setenv("FD_INTAKE_OWNER_IDS", "internal:team-a")
    monkeypatch.setenv("FD_TEAM_STORE_DIR", str(tmp_path))


def test_source_request_creates_task_from_probe_suggestion(session, tmp_path, monkeypatch):
    import fd_open_data_mcp.source_tools as st

    _allow_owner(monkeypatch, tmp_path)
    monkeypatch.setattr(st, "probe_source", lambda *a, **k: dict(GOOD_PROBE))
    out = _call("source_request", {"owner_kind": "internal", "owner_id": "team-a",
                                   "url": "http://8.8.8.8/list", "cadence": "daily"})
    assert out["status"] == "submitted", out
    task = out["task"]
    assert task["cadence"] == "0 22 * * *"  # daily 别名已展开为 UTC cron
    assert task["extraction_spec"] == GOOD_PROBE["suggested_extraction_spec"]
    assert task["label"] == "斗南花市日报"
    assert out["schedule"]["human"] == "每天 22:00 UTC（Asia/Shanghai 次日 06:00）"
    assert out["schedule"]["tz"] == "UTC"


def test_source_request_needs_fields_when_probe_has_no_structure(session, tmp_path, monkeypatch):
    import fd_open_data_mcp.source_tools as st

    _allow_owner(monkeypatch, tmp_path)
    bare = dict(GOOD_PROBE, suggested_extraction_spec=[], needs_fields=True)
    monkeypatch.setattr(st, "probe_source", lambda *a, **k: dict(bare))
    out = _call("source_request", {"owner_kind": "internal", "owner_id": "team-a",
                                   "url": "http://8.8.8.8/bare"})
    assert out["status"] == "needs_fields"
    from fd_open_data_mcp.intake import list_crawl_tasks

    s = session
    assert list_crawl_tasks(s, owner_kind="internal", owner_id="team-a") == []


def test_source_request_reports_probe_failure_and_bad_cadence(session, tmp_path, monkeypatch):
    import fd_open_data_mcp.source_tools as st

    _allow_owner(monkeypatch, tmp_path)
    blocked = {"ok": False, "stage": "safety", "reason": "ssrf:private_ip", "url": "http://127.0.0.1/x"}
    monkeypatch.setattr(st, "probe_source", lambda *a, **k: dict(blocked))
    out = _call("source_request", {"owner_kind": "internal", "owner_id": "team-a",
                                   "url": "http://127.0.0.1/x"})
    assert out["status"] == "probe_failed" and out["stage"] == "safety"

    out2 = _call("source_request", {"owner_kind": "internal", "owner_id": "team-a",
                                    "url": "http://8.8.8.8/list", "cadence": "every day"})
    assert out2["status"] == "rejected" and out2["reason"].startswith("invalid_cadence")


def test_source_request_forbids_unknown_owner(session, tmp_path, monkeypatch):
    monkeypatch.setenv("FD_INTAKE_OWNER_IDS", "internal:team-a")
    out = _call("source_request", {"owner_kind": "internal", "owner_id": "intruder",
                                   "url": "http://8.8.8.8/list"})
    assert out["error"] == "forbidden"
    out2 = _call("source_probe", {"url": "http://8.8.8.8/list",
                                  "owner_kind": "wire", "owner_id": "someone"})
    assert out2["error"] == "forbidden"

# ── 多行列表识别：数据表 / 重复卡片 ──────────────────────────────────────────
def test_analyze_html_detects_table_collection_with_preview():
    out = analyze_html(PAGE)
    col = out["suggested_collection"]
    assert col and col["mode"] == "table"
    assert col["item_selector"] == "table.quotes tr"
    assert col["fields"] == [{"name": "品种", "col": 0},
                             {"name": "均价", "col": 1},
                             {"name": "涨跌", "col": 2}]
    assert col["preview_rows"] == [
        {"品种": "玫瑰", "均价": "12.5", "涨跌": "+0.4"},
        {"品种": "百合", "均价": "18.0", "涨跌": "-0.2"},
    ]
    assert out["suggested_item_selector"] == "table.quotes tr"
    assert out["preview_rows"] == col["preview_rows"]


def test_analyze_html_detects_card_collection_and_skips_nav():
    html = """<html><head><title>房源</title></head><body>
    <nav><ul><li><a>首页</a></li><li><a>关于</a></li></ul></nav>
    <div class="cards">
      <div class="card"><h3 class="title">A公寓</h3><span class="price">3200</span></div>
      <div class="card"><h3 class="title">B公寓</h3><span class="price">4500</span></div>
      <div class="card"><h3 class="title">C公寓</h3><span class="price">5100</span></div>
    </div></body></html>"""
    out = analyze_html(html)
    col = out["suggested_collection"]
    assert col and col["mode"] == "cards"
    assert col["item_selector"] == "div.card"
    assert {"name": "title", "selector": "h3.title"} in col["fields"]
    assert {"name": "price", "selector": "span.price"} in col["fields"]
    assert [r["title"] for r in col["preview_rows"]] == ["A公寓", "B公寓", "C公寓"]
    assert out["suggested_item_selector"] == "div.card"


def test_analyze_html_bare_page_has_no_collection():
    out = analyze_html("<html><body><p>hello</p></body></html>")
    assert out["suggested_collection"] is None
    assert out["preview_rows"] == []


# ── HTTP 错误不伪装成功 + 探测连接钉 IP + 翻页候选 ────────────────────────────
def test_probe_http_error_is_failure_not_ok_page(tmp_path, monkeypatch):
    monkeypatch.setenv("FD_SOURCE_PROBE_LEDGER", str(tmp_path / "probes.jsonl"))

    def handler(req):
        import httpx

        return httpx.Response(403, text="<html><title>Access Denied</title></html>")

    out = probe_source("http://8.8.8.8/blocked", client=_client(handler))
    assert out["ok"] is False and out["stage"] == "http"
    assert out["reason"] == "http_403" and out["status_code"] == 403
    assert out.get("title") is None


def test_probe_connects_to_validated_ip_not_re_resolved(monkeypatch):
    """probe 与执行面同口径：连接钉在 check_target 校验过的 IP，防 DNS 重绑定。"""
    import socket

    from fd_open_data_mcp import target_safety

    seq = iter([["93.184.216.34"], ["10.0.0.1"]])
    monkeypatch.setattr(target_safety, "_default_resolver",
                        lambda host: next(seq))
    seen = []

    def fake_conn(address, *a, **k):
        seen.append(address[0])
        raise OSError("stop in test")

    monkeypatch.setattr(socket, "create_connection", fake_conn)
    out = probe_source("http://rebind.example/page", respect_robots=False,
                       record=False)
    assert out["ok"] is False and out["stage"] == "fetch"
    assert seen == ["93.184.216.34"]


def test_analyze_html_detects_next_link_candidates():
    rel_html = """<html><body><ul class="list"><li>A</li><li>B</li></ul>
    <a rel="next" href="/list?page=2">下一页</a></body></html>"""
    out = analyze_html(rel_html)
    assert out["suggested_pagination"]["next_selector"] == "a[rel=next]"
    assert out["suggested_pagination"]["sample_next_href"] == "/list?page=2"

    class_html = """<html><body><div class="pager">
      <a class="page-link next" href="?page=2">下一页</a></div></body></html>"""
    out2 = analyze_html(class_html)
    assert out2["suggested_pagination"]["next_selector"] == "a.next"

    text_html = """<html><body><div class="pagination">
      <a href="?page=1">上一页</a><a href="?page=2">下一页</a></div></body></html>"""
    out3 = analyze_html(text_html)
    assert out3["suggested_pagination"]["next_selector"].endswith(
        "a:nth-of-type(2)")

    li_next = """<html><body><ul class="pager"><li class="previous"><a href="?page=1">previous</a></li>
      <li class="next"><a href="page-2.html">next</a></li></ul></body></html>"""
    out4 = analyze_html(li_next)
    assert out4["suggested_pagination"]["next_selector"] == "li.next a:nth-of-type(1)"

    disabled = """<html><body><a class="next disabled" href="#" aria-disabled="true">下一页</a></body></html>"""
    assert analyze_html(disabled)["suggested_pagination"] is None


def test_analyze_html_card_fills_unclassed_fields_dedupes_wrapper_and_abs_urls():
    html = """<html><head><title>书店</title></head><body>
    <div class="catalog">
      <div class="card">
        <a href="/books/a"><img src="../img/a.jpg" alt="A"></a>
        <h3><a href="/books/a" title="A Light in the Attic">A Light in the ...</a></h3>
        <div class="product_price"><span class="price_color">£51.77</span><button>Add to basket</button></div>
      </div>
      <div class="card">
        <a href="/books/b"><img src="../img/b.jpg" alt="B"></a>
        <h3><a href="/books/b" title="Tipping the Velvet">Tipping the Velvet</a></h3>
        <div class="product_price"><span class="price_color">£53.74</span><button>Add to basket</button></div>
      </div>
      <div class="card">
        <a href="/books/c"><img src="../img/c.jpg" alt="C"></a>
        <h3><a href="/books/c" title="Soumission">Soumission</a></h3>
        <div class="product_price"><span class="price_color">£50.10</span><button>Add to basket</button></div>
      </div>
    </div></body></html>"""
    out = analyze_html(html, base_url="https://example.com/catalog/page-1.html")
    col = out["suggested_collection"]
    assert col and col["mode"] == "cards"
    names = [f["name"] for f in col["fields"]]
    assert "title" in names and "link" in names and "image" in names
    assert "price_color" in names
    assert "product_price" not in names  # 父容器含价格子字段，不重复抽整块文案
    row = col["preview_rows"][0]
    assert row["title"] == "A Light in the Attic"  # 从 title 属性取到未截断标题
    assert row["link"] == "https://example.com/books/a"
    assert row["image"] == "https://example.com/img/a.jpg"
    assert row["price_color"] == "£51.77"


def test_analyze_html_card_lazy_image_and_srcset():
    html = """<html><body><div class="catalog">
      <div class="card"><h3 class="title">A</h3>
        <img src="data:image/gif;base64,R0lGODlhAQABAAAAACw=" data-src="../img/a.jpg" alt="A">
        <span class="price">10</span></div>
      <div class="card"><h3 class="title">B</h3>
        <img src="data:image/gif;base64,R0lGODlhAQABAAAAACw=" data-src="../img/b.jpg" alt="B">
        <span class="price">20</span></div>
    </div></body></html>"""
    out = analyze_html(html, base_url="https://example.com/catalog/page-1.html")
    col = out["suggested_collection"]
    assert col and col["mode"] == "cards"
    assert [r["image"] for r in col["preview_rows"]] == [
        "https://example.com/img/a.jpg",
        "https://example.com/img/b.jpg",
    ]

    srcset_html = """<html><body><div class="catalog">
      <div class="card"><h3 class="title">A</h3>
        <img srcset="https://cdn.example.com/a-1x.webp 1x, https://cdn.example.com/a-2x.webp 2x">
        <span class="price">10</span></div>
      <div class="card"><h3 class="title">B</h3>
        <img srcset="https://cdn.example.com/b-1x.webp 1x, https://cdn.example.com/b-2x.webp 2x">
        <span class="price">20</span></div>
    </div></body></html>"""
    srcset_col = analyze_html(srcset_html)["suggested_collection"]
    assert [r["image"] for r in srcset_col["preview_rows"]] == [
        "https://cdn.example.com/a-1x.webp",
        "https://cdn.example.com/b-1x.webp",
    ]

    original_html = """<html><body><div class="catalog">
      <div class="card"><h3 class="title">A</h3><img data-original="/img/a.png"><span class="price">10</span></div>
      <div class="card"><h3 class="title">B</h3><img data-original="/img/b.png"><span class="price">20</span></div>
    </div></body></html>"""
    original_col = analyze_html(original_html, base_url="https://example.com/list/")["suggested_collection"]
    assert [r["image"] for r in original_col["preview_rows"]] == [
        "https://example.com/img/a.png", "https://example.com/img/b.png"]


def test_analyze_html_table_adds_link_column():
    html = """<html><body><table class="list">
      <tr><th>名称</th><th>价格</th></tr>
      <tr><td><a href="/item/1">苹果</a></td><td>3.5</td></tr>
      <tr><td><a href="/item/2">香蕉</a></td><td>2.5</td></tr>
    </table></body></html>"""
    out = analyze_html(html, base_url="https://example.com/fruits/")
    col = out["suggested_collection"]
    assert col and col["mode"] == "table"
    assert {"name": "名称", "col": 0} in col["fields"]
    assert {"name": "名称_link", "col": 0, "attr": "href"} in col["fields"]
    assert col["preview_rows"][0] == {
        "名称": "苹果", "价格": "3.5",
        "名称_link": "https://example.com/item/1",
    }

    # 没有链接（或全为 # 占位）的表格不追加 _link 字段
    plain = """<html><body><table class="list">
      <tr><th>名称</th><th>价格</th></tr>
      <tr><td><a href="#">苹果</a></td><td>3.5</td></tr>
      <tr><td><a href="#">香蕉</a></td><td>2.5</td></tr>
    </table></body></html>"""
    plain_col = analyze_html(plain)["suggested_collection"]
    assert [f["name"] for f in plain_col["fields"]] == ["名称", "价格"]


def test_analyze_html_bootstrap_pagination_and_head_rel_next():
    html = """<html><body><div class="list"><div class="card">A</div></div>
    <nav aria-label="pagination"><ul class="pagination">
      <li class="page-item"><a class="page-link" href="?page=1">1</a></li>
      <li class="page-item"><a class="page-link" href="?page=2">Next</a></li>
    </ul></nav></body></html>"""
    out = analyze_html(html)
    pg = out["suggested_pagination"]
    assert pg and pg["sample_next_href"] == "?page=2"
    assert pg["next_selector"] == "ul.pagination li:nth-of-type(2) a"

    aria_html = """<html><body><nav><a href="?page=2" aria-label="Next page">›</a></nav></body></html>"""
    pg2 = analyze_html(aria_html)["suggested_pagination"]
    assert pg2 and pg2["sample_next_href"] == "?page=2"

    head_html = """<html><head><link rel="next" href="/list?page=2"></head>
    <body><div class="card">A</div></body></html>"""
    pg3 = analyze_html(head_html)["suggested_pagination"]
    assert pg3 == {"next_selector": "link[rel=next]",
                   "sample_next_href": "/list?page=2", "text": None}


def test_probe_source_decodes_gbk_meta_charset():
    html = """<html><head><meta charset="gbk"><title>斗南花市日报</title></head><body>
      <table class="quotes"><tr><th>品种</th><th>均价</th></tr>
      <tr><td>玫瑰</td><td>12.5</td></tr><tr><td>百合</td><td>18.0</td></tr></table>
    </body></html>"""
    import httpx

    client = httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(
            200, content=html.encode("gbk"), headers={"content-type": "text/html"})),
        follow_redirects=False)
    out = probe_source("http://8.8.8.8/flowers", client=client,
                       respect_robots=False, record=False)
    assert out["ok"] and out["title"] == "斗南花市日报"
    col = out["suggested_collection"]
    assert col and col["mode"] == "table"
    assert col["fields"][0]["name"] == "品种"
    assert col["preview_rows"][0]["品种"] == "玫瑰"


def test_analyze_html_resolves_urls_against_base_href():
    html = """<html><head><base href="/assets/"></head><body>
      <div class="card"><h3 class="title">A</h3><img src="img/a.jpg">
        <a href="book-a">详情</a></div>
      <div class="card"><h3 class="title">B</h3><img src="img/b.jpg">
        <a href="book-b">详情</a></div>
    </body></html>"""
    out = analyze_html(html, base_url="https://example.com/list/page-1.html")
    col = out["suggested_collection"]
    assert col and col["mode"] == "cards"
    row = col["preview_rows"][0]
    assert row["image"] == "https://example.com/assets/img/a.jpg"
    assert row["link"] == "https://example.com/assets/book-a"


def test_analyze_html_card_generic_link_text_uses_title_attr():
    html = """<html><body><div class="cards">
      <div class="card"><img src="/a.jpg"><span class="price">10</span>
        <a href="/book/a" title="红楼梦">详情</a></div>
      <div class="card"><img src="/b.jpg"><span class="price">20</span>
        <a href="/book/b" title="西游记">详情</a></div>
    </div></body></html>"""
    out = analyze_html(html, base_url="https://example.com/list/")
    col = out["suggested_collection"]
    assert col and col["mode"] == "cards"
    fields = {f["name"]: f for f in col["fields"]}
    # 链接文案是泛词「详情」，但 title 属性带完整标题，应抽 title 而不是把「详情」当标题
    assert any(f.get("attr") == "title" for f in fields.values())
    rows = col["preview_rows"]
    assert any(r.get("title") == "红楼梦" for r in rows)
    assert all("详情" not in str(v) for r in rows for v in r.values())


def test_analyze_html_detail_page_enriches_single_row_fields():
    html = """<html><head><title>商品详情 - 示例店</title></head><body>
      <nav><a class="nav-link" href="/">首页</a></nav>
      <article class="product-detail">
        <h1 class="title">复古台灯</h1>
        <span class="price">¥199.00</span>
        <time class="updated">2026-12-28</time>
        <p class="description">暖黄光可调，适合书房。</p>
      </article>
      <footer><span class="copyright">© 示例店</span></footer>
    </body></html>"""
    out = analyze_html(html)
    assert out["suggested_collection"] is None
    spec = out["suggested_extraction_spec"]
    selectors = {f["selector"]: f["name"] for f in spec}
    # 唯一语义字段进入单行建议；导航/页脚不进入
    assert "h1.title" in selectors
    assert "span.price" in selectors
    assert "p.description" in selectors
    assert "time.updated" in selectors
    assert "a.nav-link" not in selectors
    assert "span.copyright" not in selectors
    assert not any(f["selector"] == "article.product-detail" for f in spec)
    from fd_open_data_mcp.user_target import validate_extraction_spec, extract_fields
    validate_extraction_spec(spec)
    row = extract_fields(html, spec)
    assert "复古台灯" in row[selectors["h1.title"]]
    assert row[selectors["span.price"]] == "¥199.00"
    assert "书房" in row[selectors["p.description"]]


def test_analyze_html_detail_page_without_repeated_fields_no_longer_needs_fields():
    html = """<html><body><h1 class="headline">单条详情</h1>
      <p class="summary">只有一条记录，没有列表容器。</p></body></html>"""
    out = analyze_html(html)
    assert out["suggested_collection"] is None
    assert out["suggested_extraction_spec"]
    assert out["suggested_extraction_spec"][0] == {"name": "title", "selector": "h1.headline"} \
        or any(f["selector"] == "h1.headline" for f in out["suggested_extraction_spec"])


def test_analyze_html_detail_page_includes_semantic_image():
    html = """<html><body><article class="detail">
      <h1 class="name">商品 A</h1>
      <img class="cover" src="../img/a.jpg" alt="A">
      <span class="price">99</span>
    </article></body></html>"""
    out = analyze_html(html)
    spec = out["suggested_extraction_spec"]
    img_fields = [f for f in spec if f.get("selector") == "img.cover"]
    assert img_fields and img_fields[0].get("attr") == "src"
    from fd_open_data_mcp.user_target import extract_fields
    row = extract_fields(html, spec, base_url="https://example.com/detail/page.html")
    assert row[img_fields[0]["name"]] == "https://example.com/img/a.jpg"


def test_analyze_html_table_thead_with_td_header():
    html = """<html><body><table class="list">
      <thead><tr><td>名称</td><td>价格</td></tr></thead>
      <tbody>
        <tr><td>苹果</td><td>3.5</td></tr>
        <tr><td>香蕉</td><td>2.5</td></tr>
      </tbody>
    </table></body></html>"""
    out = analyze_html(html)
    col = out["suggested_collection"]
    assert col and col["mode"] == "table"
    assert col["fields"] == [{"name": "名称", "col": 0}, {"name": "价格", "col": 1}]
    assert col["preview_rows"] == [{"名称": "苹果", "价格": "3.5"},
                                   {"名称": "香蕉", "价格": "2.5"}]


def test_probe_source_detail_page_does_not_ask_for_fields():
    import httpx

    html = """<html><head><title>详情</title></head><body>
      <h1 class="name">商品 A</h1><span class="price">99</span>
      <p class="summary">简介内容</p></body></html>"""
    client = httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, text=html)),
        follow_redirects=False)
    out = probe_source("http://8.8.8.8/item/1", client=client,
                       respect_robots=False, record=False)
    assert out["ok"] and out["needs_fields"] is False
    selectors = [f["selector"] for f in out["suggested_extraction_spec"]]
    assert "h1.name" in selectors and "span.price" in selectors
