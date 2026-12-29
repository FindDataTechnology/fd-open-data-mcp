"""云采集新形态：键值表拍平、JSON/嵌入式 JSON、更多分页、复杂表格与跨页去重。"""
from __future__ import annotations

import json

import httpx

from fd_open_data_mcp.json_source import (
    analyze_json_payload, extract_json_rows, parse_json_path,
)
from fd_open_data_mcp.source_probe import analyze_html, probe_source
from fd_open_data_mcp.user_target import (
    extract_fields, extract_rows, fetch_and_extract, find_next_url,
)


def _client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler),
                        follow_redirects=False)


# ── 键值规格表 ────────────────────────────────────────────────────────────────

def test_kv_table_flattens_to_single_row_preview_and_extracts():
    html = """<html><head><title>商品详情</title></head><body>
      <h1 class="name">示例商品</h1>
      <table class="spec">
        <tr><th>价格</th><td>199</td></tr>
        <tr><th>材质</th><td>纯棉</td></tr>
        <tr><th>产地</th><td>深圳</td></tr>
      </table>
    </body></html>"""
    out = analyze_html(html)
    assert out["suggested_collection"] is None
    names = [f["name"] for f in out["suggested_extraction_spec"]]
    assert names == ["价格", "材质", "产地"]
    assert out["preview_rows"] == [{"价格": "199", "材质": "纯棉", "产地": "深圳"}]
    row = extract_fields(html, out["suggested_extraction_spec"])
    assert row == {"价格": "199", "材质": "纯棉", "产地": "深圳"}


def test_kv_table_does_not_break_list_table_with_row_headers():
    html = """<html><body><table class="grid">
      <tr><th>品种</th><th>均价</th></tr>
      <tr><td>玫瑰</td><td>12.5</td></tr>
      <tr><td>百合</td><td>18</td></tr>
    </table></body></html>"""
    out = analyze_html(html)
    col = out["suggested_collection"]
    assert col and col["mode"] == "table"
    assert [f["name"] for f in col["fields"]] == ["品种", "均价"]


# ── JSON 与嵌入式 JSON ───────────────────────────────────────────────────────

def test_json_payload_analysis_paths_fields_and_next():
    data = {"data": {"items": [
        {"id": 1, "name": "A", "meta": {"tag": "x"}},
        {"id": 2, "name": "B", "meta": {"tag": "y"}},
    ], "next": "/api/list?page=2"}}
    out = analyze_json_payload(data)
    col = out["suggested_collection"]
    assert col["mode"] == "json_list"
    assert col["item_selector"] == "$.data.items"
    assert {f["name"] for f in col["fields"]} == {"id", "name", "meta_tag"}
    assert col["preview_rows"][0] == {"id": 1, "name": "A", "meta_tag": "x"}
    assert out["suggested_pagination"]["next_selector"] == "$.data.next"


def test_json_path_parser_supports_brackets_and_validation():
    assert parse_json_path("$.a.b[0]") == ["a", "b", 0]
    assert parse_json_path("$['a.b']") == ["a.b"]
    assert parse_json_path("$") == []
    rows = extract_json_rows(
        {"rows": [{"id": 1, "a": {"b": ["v0", "v1"]}},
                  {"id": 2, "a": {"b": ["v2"]}}]},
        [{"name": "id", "json_path": "$.id"},
         {"name": "v", "json_path": "$.a.b[1]"}],
        item_selector="$.rows")
    assert rows == [{"id": 1, "v": "v1"}, {"id": 2, "v": None}]


def test_probe_source_json_body_detects_collection():
    payload = {"data": {"items": [
        {"id": 1, "name": "A"}, {"id": 2, "name": "B"},
    ], "next": None}}
    client = _client(lambda req: httpx.Response(
        200, text=json.dumps(payload), headers={"content-type": "application/json"}))
    out = probe_source("http://8.8.8.8/api/items", client=client,
                       respect_robots=False, record=False)
    assert out["ok"] and out["suggested_collection"]["mode"] == "json_list"
    assert out["suggested_collection"]["item_selector"] == "$.data.items"
    assert out["suggested_collection"]["row_count"] == 2


def test_fetch_json_api_with_next_and_cross_page_dedupe():
    def router(req):
        u = str(req.url)
        if "page=2" in u:
            return httpx.Response(200, json={
                "data": {"items": [
                    {"id": 2, "name": "B"}, {"id": 3, "name": "C"},
                    {"id": 3, "name": "C"},
                ], "next": None}})
        return httpx.Response(200, json={
            "data": {"items": [
                {"id": 1, "name": "A"}, {"id": 2, "name": "B"},
            ], "next": "/api/items?page=2"}})

    spec = [{"name": "id", "json_path": "$.id"},
            {"name": "name", "json_path": "$.name"}]
    res = fetch_and_extract(
        {"url_template": "http://8.8.8.8/api/items",
         "item_selector": "$.data.items",
         "next_selector": "$.data.next", "max_pages": 5},
        spec, client=_client(router), respect_robots=False)
    assert res["ok"] and res["pages"] == 2
    assert [(r["id"], r["name"]) for r in res["rows"]] == [
        (1, "A"), (2, "B"), (3, "C"), (3, "C")]
    assert res["deduped_rows"] == 1
    assert [r["_page"] for r in res["rows"]] == [1, 1, 2, 2]


def test_embedded_next_data_json_probe_and_fetch():
    payload = {"props": {"pageProps": {"products": [
        {"name": "苹果", "price": 3.5}, {"name": "香蕉", "price": 2.5},
    ]}}}
    html = ("<html><head><title>商店</title></head><body><div id=\"app\"></div>"
            "<script id=\"__NEXT_DATA__\" type=\"application/json\">"
            + json.dumps(payload, ensure_ascii=False) + "</script></body></html>")
    out = analyze_html(html)
    col = out["suggested_collection"]
    assert col and col["mode"] == "json_list"
    assert col["item_selector"] == "$.props.pageProps.products"
    assert out["json_script_selector"] == "script#__NEXT_DATA__"
    assert col["preview_rows"][0]["name"] == "苹果"

    spec = col["fields"]
    res = fetch_and_extract(
        {"url_template": "http://8.8.8.8/page",
         "item_selector": col["item_selector"],
         "json_script_selector": out["json_script_selector"]},
        spec,
        client=_client(lambda req: httpx.Response(200, text=html)),
        respect_robots=False)
    assert res["ok"] and [r["name"] for r in res["rows"]] == ["苹果", "香蕉"]


def test_single_json_object_extracts_one_row():
    spec = [{"name": "title", "json_path": "$.title"},
            {"name": "price", "json_path": "$.price"}]
    res = fetch_and_extract(
        {"url_template": "http://8.8.8.8/api/item/1"}, spec,
        client=_client(lambda req: httpx.Response(200, json={"title": "X", "price": 9})),
        respect_robots=False)
    assert res["ok"] and res["rows"] == [{"title": "X", "price": 9, "_url": "http://8.8.8.8/api/item/1"}]


# ── 分页形态 ─────────────────────────────────────────────────────────────────

def test_numbered_pagination_without_next_prefers_visible_or_url_page():
    html = """<html><body>
      <div class="pagination">
        <a href="?page=1">1</a><span class="active">2</span>
        <a href="?page=3">3</a><a href="?page=4">4</a>
      </div></body></html>"""
    pg = analyze_html(html, base_url="https://example.com/list?page=2")["suggested_pagination"]
    assert pg and pg["sample_next_href"] == "?page=3"
    assert pg["text"] == "3"

    html2 = """<html><body><ul class="pagination">
      <li><a href="?page=1">1</a></li>
      <li><a href="?page=2">2</a></li>
      <li><a href="?page=3">3</a></li>
    </ul></body></html>"""
    pg2 = analyze_html(html2, base_url="https://example.com/list?page=2")["suggested_pagination"]
    assert pg2 and pg2["sample_next_href"] == "?page=3"


def test_load_more_button_and_data_url_controls():
    html = """<html><body>
      <button class="load-more" data-url="/list?page=2">加载更多</button>
    </body></html>"""
    pg = analyze_html(html, base_url="https://example.com/list")["suggested_pagination"]
    assert pg and pg["sample_next_href"] == "/list?page=2"
    nxt = find_next_url(html, pg["next_selector"], "https://example.com/list")
    assert nxt == "https://example.com/list?page=2"

    div_html = """<html><body>
      <div class="pagination-next" data-href="?page=2">下一页</div>
    </body></html>"""
    pg2 = analyze_html(div_html, base_url="https://example.com/list")["suggested_pagination"]
    assert pg2 and pg2["sample_next_href"] == "?page=2"
    assert find_next_url(div_html, pg2["next_selector"], "https://example.com/list") == \
        "https://example.com/list?page=2"


def test_select_pagination_probe_and_follow():
    html = """<html><body>
      <select name="page" data-url-template="/list?page={value}">
        <option value="1" selected>1</option>
        <option value="2">2</option>
        <option value="3">3</option>
      </select></body></html>"""
    pg = analyze_html(html, base_url="https://example.com/list?page=1")["suggested_pagination"]
    assert pg and pg["next_selector"] == "select[name=page]"
    assert pg["sample_next_href"] == "https://example.com/list?page=2"
    assert find_next_url(html, pg["next_selector"], "https://example.com/list?page=1") == \
        "https://example.com/list?page=2"

    html_no_selected = """<html><body>
      <select name="page">
        <option value="1">1</option><option value="2">2</option>
        <option value="3">3</option>
      </select></body></html>"""
    pg2 = analyze_html(html_no_selected, base_url="https://example.com/list?page=2")["suggested_pagination"]
    assert pg2 and pg2["sample_next_href"].endswith("page=3")
    assert find_next_url(html_no_selected, pg2["next_selector"],
                         "https://example.com/list?page=2") == \
        "https://example.com/list?page=3"


def test_fetch_follows_numbered_pagination_from_probe_selector():
    def page(n, active=False):
        links = "".join(
            f"<a href='?page={i}'>{'<span class=active'+str(i)+'>'+str(i)+'</span>' if i == n else str(i)}</a>"
            for i in range(1, 4))
        # 用合法 HTML 重新构造当前页高亮
        links = "".join(
            (f"<span class='active'>{i}</span>" if i == n else f"<a href='?page={i}'>{i}</a>")
            for i in range(1, 4))
        return (f"<html><body><span class='item'>第{n}页</span>"
                f"<div class='pagination'>{links}</div></body></html>")

    def router(req):
        u = str(req.url)
        if "page=2" in u:
            return httpx.Response(200, text=page(2))
        if "page=3" in u:
            return httpx.Response(200, text=page(3))
        return httpx.Response(200, text=page(1))

    probe = analyze_html(page(1), base_url="http://8.8.8.8/list")
    pg = probe["suggested_pagination"]
    assert pg and pg["sample_next_href"] == "?page=2"
    res = fetch_and_extract(
        {"url_template": "http://8.8.8.8/list",
         "item_selector": "span.item",
         "next_selector": pg["next_selector"], "max_pages": 5},
        [{"name": "page", "self": True}],
        client=_client(router), respect_robots=False)
    assert res["ok"] and res["pages"] == 3
    assert [r["page"] for r in res["rows"]] == ["第1页", "第2页", "第3页"]


# ── 复杂表格与去重 ───────────────────────────────────────────────────────────

def test_rowspan_colspan_table_probe_and_extract():
    html = """<html><body><table class="grid">
      <tr><th>品类</th><th colspan="2">销量</th></tr>
      <tr><td rowspan="2">水果</td><td>苹果</td><td>10</td></tr>
      <tr><td>香蕉</td><td>20</td></tr>
    </table></body></html>"""
    out = analyze_html(html)
    col = out["suggested_collection"]
    assert col and col["mode"] == "table"
    assert col["preview_rows"] == [
        {"品类": "水果", "销量": "苹果", "销量_2": "10"},
        {"品类": "水果", "销量": "香蕉", "销量_2": "20"},
    ]
    rows = extract_rows(html, col["fields"], item_selector=col["item_selector"])
    assert rows[1]["品类"] == "水果" and rows[1]["销量"] == "香蕉"
    assert rows[1]["销量_2"] == "20"


def test_fetch_dedupes_rows_repeated_from_previous_page_only():
    def page(rows, next_href):
        trs = "".join(f"<tr><td>{a}</td><td>{b}</td></tr>" for a, b in rows)
        link = f"<a rel='next' href='{next_href}'>下一页</a>" if next_href else ""
        return (f"<html><body><table class='list'><tr><th>A</th><th>B</th></tr>"
                f"{trs}</table>{link}</body></html>")

    def router(req):
        u = str(req.url)
        if "page=2" in u:
            return httpx.Response(200, text=page([("b", "2"), ("c", "3")], None))
        return httpx.Response(200, text=page([("a", "1"), ("b", "2"), ("a", "1")], "/list?page=2"))

    res = fetch_and_extract(
        {"url_template": "http://8.8.8.8/list", "item_selector": "table.list tr",
         "next_selector": "a[rel=next]", "max_pages": 4},
        [{"name": "A", "col": 0}, {"name": "B", "col": 1}],
        client=_client(router), respect_robots=False)
    assert res["ok"] and res["pages"] == 2
    # 同页重复的 a/1 保留两份；上一页已有的 b/2 从第 2 页去掉
    assert [(r["A"], r["B"]) for r in res["rows"]] == [
        ("a", "1"), ("b", "2"), ("a", "1"), ("c", "3")]
    assert res["deduped_rows"] == 1