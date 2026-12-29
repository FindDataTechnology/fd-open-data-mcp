"""B-tier user-target fetch + extract primitives (crawl-intake 2.4/7.2 code)."""
from __future__ import annotations

import httpx
import pytest

from fd_open_data_mcp.user_target import (
    validate_extraction_spec, extract_fields, fetch_and_extract,
)

HTML = """
<html><body>
  <h1 class="title">头衔 <b>加粗</b></h1>
  <span id="price" data-c="CNY">12.5</span>
  <div class="row"><span class="n">a</span></div>
</body></html>
"""

SPEC = [
    {"name": "title", "selector": "h1.title"},
    {"name": "price", "selector": "#price"},
    {"name": "unit", "selector": "#price", "attr": "data-c"},
    {"name": "const_v", "const": 42},
]


def test_validate_extraction_spec():
    with pytest.raises(ValueError):
        validate_extraction_spec([])
    with pytest.raises(ValueError):
        validate_extraction_spec([{"name": "x"}])           # 无 selector/const
    with pytest.raises(ValueError):
        validate_extraction_spec([{"name": "x", "selector": "a"},
                                  {"name": "x", "selector": "b"}])  # 重名
    validate_extraction_spec([{"name": "x", "selector": "a"}])


def test_extract_fields():
    out = extract_fields(HTML, SPEC)
    assert "头衔" in out["title"] and "加粗" in out["title"]  # 子孙文本聚合
    assert out["price"] == "12.5"
    assert out["unit"] == "CNY"
    assert out["const_v"] == 42


def test_extract_miss_is_none():
    out = extract_fields(HTML, [{"name": "nope", "selector": ".absent"}])
    assert out["nope"] is None


def _client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler),
                        follow_redirects=False)


def test_fetch_and_extract_ok():
    client = _client(lambda req: httpx.Response(200, text=HTML))
    res = fetch_and_extract({"url_template": "http://8.8.8.8/page"}, SPEC,
                            client=client)
    assert res["ok"]
    assert res["rows"][0]["price"] == "12.5"


def test_redirect_to_private_blocked():
    def handler(req):
        if str(req.url).endswith("/page"):
            return httpx.Response(302, headers={"location": "http://10.0.0.1/x"})
        return httpx.Response(200, text=HTML)
    client = _client(handler)
    res = fetch_and_extract({"url_template": "http://8.8.8.8/page"}, SPEC,
                            client=client)
    assert not res["ok"] and res["reason"].startswith("ssrf")


def test_bad_scheme_blocked():
    res = fetch_and_extract({"url_template": "file:///etc/passwd"}, SPEC,
                            client=_client(lambda r: httpx.Response(200, text="")))
    assert not res["ok"] and res["reason"] == "scheme"


def test_robots_disallow_blocks():
    def handler(req):
        if str(req.url).endswith("/robots.txt"):
            return httpx.Response(200, text="User-agent: *\nDisallow: /page\n")
        return httpx.Response(200, text=HTML)
    res = fetch_and_extract({"url_template": "http://8.8.8.8/page"}, SPEC,
                            client=_client(handler))
    assert not res["ok"] and res["reason"] == "robots"


def test_robots_can_be_disabled():
    def handler(req):
        if str(req.url).endswith("/robots.txt"):
            return httpx.Response(200, text="User-agent: *\nDisallow: /page\n")
        return httpx.Response(200, text=HTML)
    res = fetch_and_extract({"url_template": "http://8.8.8.8/page"}, SPEC,
                            client=_client(handler), respect_robots=False)
    assert res["ok"]


# ── task 2.2: 解析与连接锁定同一批 IP（防 DNS 重绑定）─────────────────────────
def test_connect_uses_validated_ip_not_re_resolved(monkeypatch):
    """check_target 校验到公网 IP 后，连接必须用它，而不是再解析一次。"""
    import socket

    from fd_open_data_mcp import target_safety
    from fd_open_data_mcp.user_target import fetch_and_extract

    # 第一次（校验）解析出公网 IP；若 fetch 层重新解析会拿到私网地址。
    seq = iter([["93.184.216.34"], ["10.0.0.1"]])
    monkeypatch.setattr(target_safety, "_default_resolver",
                        lambda host: next(seq))
    seen = []

    def fake_conn(address, *a, **k):
        seen.append(address[0])
        raise OSError("stop in test")

    monkeypatch.setattr(socket, "create_connection", fake_conn)
    with pytest.raises(httpx.ConnectError):
        fetch_and_extract({"url_template": "http://rebind.example/page"}, SPEC,
                          respect_robots=False)
    assert seen == ["93.184.216.34"]


def test_pinned_connect_preserves_host_header():
    """连到定死的 IP，但 Host 头仍是原域名（URL 未被改写）。"""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from fd_open_data_mcp.user_target import _PinnedBackend

    captured = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            captured["host"] = self.headers.get("Host")
            body = b"<html><body><span id='price'>1</span></body></html>"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.handle_request)
    t.start()
    try:
        import httpcore
        port = srv.server_address[1]
        transport = httpx.HTTPTransport()
        transport._pool = httpcore.ConnectionPool(
            network_backend=_PinnedBackend({"example.com": "127.0.0.1"}))
        client = httpx.Client(transport=transport)
        try:
            resp = client.get(f"http://example.com:{port}/")
        finally:
            client.close()
        assert resp.status_code == 200 and "1" in resp.text
        assert captured["host"] == f"example.com:{port}"
    finally:
        srv.server_close()
        t.join()


def test_unpinned_backend_uses_hostname(monkeypatch):
    """无 resolved_ips 时行为不变：按原 hostname 连接（向后兼容）。"""
    import socket

    from fd_open_data_mcp.user_target import _PinnedBackend

    seen = []

    def fake_conn(address, *a, **k):
        seen.append(address)
        raise OSError("stop in test")

    monkeypatch.setattr(socket, "create_connection", fake_conn)
    with pytest.raises(Exception):  # httpcore 把 OSError 包成 ConnectError
        _PinnedBackend({}).connect_tcp("plain.example", 80)
    assert seen == [("plain.example", 80)]
class _FakeProxy:
    """Records the acquire/release contract; returns a leased upstream."""

    def __init__(self):
        from fd_open_data_mcp.proxy.injection import Acquisition
        self.acq = Acquisition(upstream_url="http://proxy.local:8080",
                               addr_id=7, provider="p1")
        self.releases = []

    def acquire(self, source, exclude=None):
        self.source = source
        return self.acq

    def release(self, source, addr_id, provider, outcome):
        self.releases.append((source, addr_id, provider, outcome))


def _patch_httpx_client(monkeypatch, handler):
    """fetch_and_extract 自建 client 时套上 MockTransport，不出网。"""
    Real = httpx.Client

    def factory(*args, **kwargs):
        return Real(transport=httpx.MockTransport(handler),
                    follow_redirects=False)

    monkeypatch.setattr(httpx, "Client", factory)


def test_fetch_releases_egress_on_success(monkeypatch):
    _patch_httpx_client(monkeypatch, lambda req: httpx.Response(200, text=HTML))
    proxy = _FakeProxy()
    res = fetch_and_extract({"url_template": "http://8.8.8.8/page"}, SPEC,
                            proxy_client=proxy, owner_kind="internal",
                            owner_id="team-a")
    assert res["ok"]
    assert proxy.releases == [("intake:internal:team-a:8.8.8.8", 7, "p1", "ok")]


def test_fetch_releases_egress_on_failure(monkeypatch):
    def handler(req):
        if str(req.url).endswith("/robots.txt"):
            return httpx.Response(200, text="")
        raise httpx.ConnectError("boom", request=req)

    _patch_httpx_client(monkeypatch, handler)
    proxy = _FakeProxy()
    with pytest.raises(httpx.ConnectError):
        fetch_and_extract({"url_template": "http://8.8.8.8/page"}, SPEC,
                          proxy_client=proxy, owner_kind="internal",
                          owner_id="team-a")
    # 传输失败记 transient，D4 连续失败熔断才能在 B 档触发
    assert proxy.releases == [("intake:internal:team-a:8.8.8.8", 7, "p1",
                               "transient")]


def test_fetch_releases_blocked_outcome_for_policy_reject(monkeypatch):
    def handler(req):
        if str(req.url).endswith("/page"):
            return httpx.Response(302, headers={"location": "http://10.0.0.1/x"})
        return httpx.Response(200, text="")

    _patch_httpx_client(monkeypatch, handler)
    proxy = _FakeProxy()
    res = fetch_and_extract({"url_template": "http://8.8.8.8/page"}, SPEC,
                            proxy_client=proxy, owner_kind="internal",
                            owner_id="team-a")
    assert res["reason"].startswith("ssrf")
    assert proxy.releases[-1][-1] == "blocked"


def test_fetch_ships_dark_is_clean_noop(monkeypatch):
    from fd_open_data_mcp.proxy.injection import proxy_client
    monkeypatch.delenv("FD_PROXY_FORWARDER", raising=False)
    _patch_httpx_client(monkeypatch, lambda req: httpx.Response(200, text=HTML))
    res = fetch_and_extract({"url_template": "http://8.8.8.8/page"}, SPEC,
                            proxy_client=proxy_client, owner_kind="internal",
                            owner_id="team-a")
    assert res["ok"]  # direct sentinel；release 在未配置时 no-op，不出网


# ── 多行列表/表格抽取（item_selector + col/self）────────────────────────────
TABLE_HTML = """
<html><body><table class="quotes">
  <tr><th>品种</th><th>均价</th><th>涨跌</th></tr>
  <tr><td class="name">玫瑰</td><td>12.5</td><td>+0.4</td></tr>
  <tr><td class="name">百合</td><td>18.0</td><td>-0.2</td></tr>
</table></body></html>"""

CARD_HTML = """
<html><body>
  <div class="card"><h3 class="title">A公寓</h3><span class="price">3200</span><a class="link" href="/a">详情</a></div>
  <div class="card"><h3 class="title">B公寓</h3><span class="price">4500</span><a class="link" href="/b">详情</a></div>
</body></html>"""


def test_extract_rows_table_cols_skips_header():
    from fd_open_data_mcp.user_target import extract_rows

    spec = [{"name": "品种", "col": 0}, {"name": "均价", "col": 1}, {"name": "涨跌", "col": 2}]
    rows = extract_rows(TABLE_HTML, spec, item_selector="table.quotes tr")
    assert rows == [
        {"品种": "玫瑰", "均价": "12.5", "涨跌": "+0.4"},
        {"品种": "百合", "均价": "18.0", "涨跌": "-0.2"},
    ]


def test_extract_rows_cards_and_self_field():
    from fd_open_data_mcp.user_target import extract_rows

    spec = [
        {"name": "title", "selector": "h3.title"},
        {"name": "price", "selector": "span.price"},
        {"name": "href", "selector": "a.link", "attr": "href"},
    ]
    rows = extract_rows(CARD_HTML, spec, item_selector="div.card")
    assert [r["title"] for r in rows] == ["A公寓", "B公寓"]
    assert rows[0]["price"] == "3200" and rows[0]["href"] == "/a"
    self_rows = extract_rows("<ul><li class='tag'>alpha</li><li class='tag'>beta</li></ul>",
                             [{"name": "label", "self": True}], item_selector="li.tag")
    assert self_rows == [{"label": "alpha"}, {"label": "beta"}]


def test_extract_rows_respects_max_rows_and_drops_empty():
    from fd_open_data_mcp.user_target import extract_rows

    rows = extract_rows(TABLE_HTML, [{"name": "品种", "col": 0}],
                        item_selector="table.quotes tr", max_rows=1)
    assert rows == [{"品种": "玫瑰"}]
    empty = extract_rows("<div class='card'></div><div class='card'></div>",
                         [{"name": "x", "selector": "span"}], item_selector="div.card")
    assert empty == []


def test_validate_extraction_spec_accepts_col_self_and_rejects_bad():
    validate_extraction_spec([{"name": "品种", "col": 0}])
    validate_extraction_spec([{"name": "label", "self": True}])
    with pytest.raises(ValueError):
        validate_extraction_spec([{"name": "x", "col": -1}])
    from fd_open_data_mcp.user_target import validate_item_selector
    validate_item_selector("table.quotes tr")
    with pytest.raises(ValueError):
        validate_item_selector("   ")


def test_fetch_and_extract_list_rows_ok():
    client = _client(lambda req: httpx.Response(200, text=CARD_HTML))
    res = fetch_and_extract(
        {"url_template": "http://8.8.8.8/list", "item_selector": "div.card", "max_rows": 1},
        [{"name": "title", "selector": "h3.title"}], client=client)
    assert res["ok"] and len(res["rows"]) == 1
    assert res["rows"][0]["title"] == "A公寓"
    assert res["rows"][0]["_url"] == "http://8.8.8.8/list"


def test_fetch_and_extract_http_error_fails():
    client = _client(lambda req: httpx.Response(404, text="not found"))
    res = fetch_and_extract({"url_template": "http://8.8.8.8/missing"}, SPEC, client=client)
    assert not res["ok"] and res["reason"] == "http_404"


# ── 翻页：next_selector 跨页合并、上限、循环与后续页失败 ──────────────────────
PAGED_SPEC = [{"name": "品种", "col": 0}, {"name": "均价", "col": 1}]


def _paged_page(rows, next_href=None):
    trs = "".join(f"<tr><td>{n}</td><td>{p}</td></tr>" for n, p in rows)
    link = f'<a rel="next" href="{next_href}">下一页</a>' if next_href else ""
    return (f"<html><body><table class='quotes'><tr><th>品种</th><th>均价</th></tr>"
            f"{trs}</table>{link}</body></html>")


def test_fetch_and_extract_follows_pagination_and_merges_rows():
    def router(req):
        u = str(req.url)
        if u.endswith("/list"):
            return httpx.Response(200, text=_paged_page([("玫瑰", "12.5")], "/list?page=2"))
        if u.endswith("page=2"):
            return httpx.Response(200, text=_paged_page([("百合", "18.0")], "/list?page=3"))
        if u.endswith("page=3"):
            return httpx.Response(200, text=_paged_page([("菊花", "9.0")]))
        return httpx.Response(404)

    res = fetch_and_extract(
        {"url_template": "http://8.8.8.8/list", "item_selector": "table.quotes tr",
         "next_selector": "a[rel=next]", "max_pages": 5},
        PAGED_SPEC, client=_client(router), respect_robots=False)
    assert res["ok"] and res["pages"] == 3
    assert [r["品种"] for r in res["rows"]] == ["玫瑰", "百合", "菊花"]
    assert [r["_page"] for r in res["rows"]] == [1, 2, 3]


def test_fetch_and_extract_pagination_respects_max_pages_and_max_rows_and_cycle():
    def router(req):
        u = str(req.url)
        if u.endswith("/list"):
            return httpx.Response(200, text=_paged_page([("A", "1"), ("B", "2")], "/list?page=2"))
        return httpx.Response(200, text=_paged_page([("C", "3")], "/list?page=2"))  # 循环指回自己

    base = {"url_template": "http://8.8.8.8/list", "item_selector": "table.quotes tr",
            "next_selector": "a[rel=next]"}
    res = fetch_and_extract(dict(base, max_pages=1), PAGED_SPEC,
                            client=_client(router), respect_robots=False)
    assert res["pages"] == 1 and [r["品种"] for r in res["rows"]] == ["A", "B"]

    res2 = fetch_and_extract(dict(base, max_rows=2), PAGED_SPEC,
                             client=_client(router), respect_robots=False)
    assert res2["pages"] == 1 and len(res2["rows"]) == 2

    # page=2 指回 page=3（自循环）应停止，不无限翻页
    def cyc(req):
        if str(req.url).endswith("/list"):
            return httpx.Response(200, text=_paged_page([("A", "1")], "/list?page=2"))
        return httpx.Response(200, text=_paged_page([("B", "2")], "/list?page=2"))
    res3 = fetch_and_extract(dict(base), PAGED_SPEC, client=_client(cyc),
                             respect_robots=False)
    assert res3["pages"] == 2 and [r["品种"] for r in res3["rows"]] == ["A", "B"]


def test_fetch_and_extract_later_page_blocked_returns_partial():
    def router(req):
        if str(req.url).endswith("/list"):
            return httpx.Response(200, text=_paged_page([("A", "1")], "/list?page=2"))
        return httpx.Response(302, headers={"location": "http://10.0.0.1/secret"})

    res = fetch_and_extract(
        {"url_template": "http://8.8.8.8/list", "item_selector": "table.quotes tr",
         "next_selector": "a[rel=next]"},
        PAGED_SPEC, client=_client(router), respect_robots=False)
    assert res["ok"] and res["pages"] == 1
    assert [r["品种"] for r in res["rows"]] == ["A"]
    assert res["partial_reason"].startswith("ssrf")


def test_extract_rows_resolves_relative_urls_against_page_url():
    from fd_open_data_mcp.user_target import extract_rows

    html = """<div class="card">
      <a class="link" href="/p/1">详情</a>
      <img class="thumb" src="../img/1.jpg">
      <a class="abs" href="https://cdn.example.com/x">外部</a>
      <a class="js" href="javascript:void(0)">无</a>
      <span class="price">10</span>
    </div>"""
    spec = [
        {"name": "link", "selector": "a.link", "attr": "href"},
        {"name": "img", "selector": "img.thumb", "attr": "src"},
        {"name": "abs", "selector": "a.abs", "attr": "href"},
        {"name": "js", "selector": "a.js", "attr": "href"},
        {"name": "price", "selector": "span.price"},
    ]
    rows = extract_rows(html, spec, item_selector="div.card",
                        base_url="https://example.com/list/page-1.html")
    assert rows[0]["link"] == "https://example.com/p/1"
    assert rows[0]["img"] == "https://example.com/img/1.jpg"
    assert rows[0]["abs"] == "https://cdn.example.com/x"
    assert rows[0]["js"] == "javascript:void(0)"
    assert rows[0]["price"] == "10"


def test_fetch_and_extract_resolves_urls_per_page():
    def router(req):
        u = str(req.url)
        if u.endswith("/list"):
            return httpx.Response(200, text="""<div class="card">
              <h3 class="title">A</h3><a class="link" href="/p/a">详情</a>
              </div><a rel="next" href="/list?page=2">下一页</a>""")
        if u.endswith("page=2"):
            return httpx.Response(200, text="""<div class="card">
              <h3 class="title">B</h3><a class="link" href="../p/b">详情</a>
              </div>""")
        return httpx.Response(404)

    res = fetch_and_extract(
        {"url_template": "http://8.8.8.8/list", "item_selector": "div.card",
         "next_selector": "a[rel=next]"},
        [{"name": "title", "selector": "h3.title"},
         {"name": "link", "selector": "a.link", "attr": "href"}],
        client=_client(router), respect_robots=False)
    assert res["ok"] and res["pages"] == 2
    assert [r["title"] for r in res["rows"]] == ["A", "B"]
    assert res["rows"][0]["link"] == "http://8.8.8.8/p/a"
    assert res["rows"][1]["link"] == "http://8.8.8.8/p/b"


def test_extract_rows_table_col_attr_reads_descendant_and_srcset():
    from fd_open_data_mcp.user_target import extract_rows

    html = """<table class="list">
      <tr><th>名称</th><th>封面</th></tr>
      <tr><td><a href="/item/1"><span>苹果</span></a></td>
          <td><img srcset="../img/1.webp 1x, ../img/1@2x.webp 2x"></td></tr>
      <tr><td><a href="/item/2">香蕉</a></td><td><img data-src="/img/2.png"></td></tr>
    </table>"""
    spec = [
        {"name": "名称", "col": 0},
        {"name": "名称_link", "col": 0, "attr": "href"},
        {"name": "封面", "col": 1, "attr": "srcset"},
        {"name": "封面_src", "col": 1, "attr": "data-src"},
    ]
    rows = extract_rows(html, spec, item_selector="table.list tr",
                        base_url="https://example.com/fruits/index.html")
    assert rows[0]["名称"] == "苹果"
    assert rows[0]["名称_link"] == "https://example.com/item/1"
    assert rows[0]["封面"] == "https://example.com/img/1.webp"
    assert rows[0]["封面_src"] is None
    assert rows[1]["名称_link"] == "https://example.com/item/2"
    assert rows[1]["封面_src"] == "https://example.com/img/2.png"


def test_fetch_and_extract_bootstrap_next_selector_from_probe():
    def router(req):
        u = str(req.url)
        if u.endswith("/list") or u.endswith("/list?page=1"):
            return httpx.Response(200, text="""<html><body>
              <div class="card"><h3 class="title">A</h3></div>
              <ul class="pagination">
                <li class="page-item"><a class="page-link" href="?page=1">1</a></li>
                <li class="page-item"><a class="page-link" href="?page=2">Next</a></li>
              </ul></body></html>""")
        if u.endswith("page=2"):
            return httpx.Response(200, text="""<html><body>
              <div class="card"><h3 class="title">B</h3></div></body></html>""")
        return httpx.Response(404)

    res = fetch_and_extract(
        {"url_template": "http://8.8.8.8/list", "item_selector": "div.card",
         "next_selector": "ul.pagination li:nth-of-type(2) a", "max_pages": 3},
        [{"name": "title", "selector": "h3.title"}],
        client=_client(router), respect_robots=False)
    assert res["ok"] and res["pages"] == 2
    assert [r["title"] for r in res["rows"]] == ["A", "B"]


def test_fetch_and_extract_decodes_meta_gbk_without_header_charset():
    gbk_html = """<html><head><meta charset="gbk"><title>商品列表</title></head>
    <body><div class="card"><h3 class="title">苹果</h3><span class="price">3.5</span></div>
    <div class="card"><h3 class="title">香蕉</h3><span class="price">2.5</span></div></body></html>"""
    raw = gbk_html.encode("gbk")
    client = _client(lambda req: httpx.Response(
        200, content=raw, headers={"content-type": "text/html"}))
    res = fetch_and_extract(
        {"url_template": "http://8.8.8.8/fruits", "item_selector": "div.card"},
        [{"name": "title", "selector": "h3.title"},
         {"name": "price", "selector": "span.price"}],
        client=client, respect_robots=False)
    assert res["ok"]
    assert [r["title"] for r in res["rows"]] == ["苹果", "香蕉"]
    assert res["rows"][0]["price"] == "3.5"


def test_fetch_and_extract_decodes_gbk_when_header_says_latin1():
    gbk_html = """<html><head><meta http-equiv="Content-Type" content="text/html; charset=gb2312">
    <title>列表</title></head><body>
    <div class="card"><h3 class="title">玫瑰</h3></div>
    <div class="card"><h3 class="title">百合</h3></div></body></html>"""
    raw = gbk_html.encode("gb18030")
    client = _client(lambda req: httpx.Response(
        200, content=raw, headers={"content-type": "text/html; charset=ISO-8859-1"}))
    res = fetch_and_extract(
        {"url_template": "http://8.8.8.8/flowers", "item_selector": "div.card"},
        [{"name": "title", "selector": "h3.title"}],
        client=client, respect_robots=False)
    assert res["ok"]
    assert [r["title"] for r in res["rows"]] == ["玫瑰", "百合"]


def test_extract_and_next_respect_base_href():
    from fd_open_data_mcp.user_target import extract_rows, find_next_url

    html = """<html><head><base href="/catalog/"></head><body>
      <div class="card"><a class="link" href="item-1.html">详情</a></div>
      <div class="card"><a class="link" href="item-2.html">详情</a></div>
      <a rel="next" href="?page=2">下一页</a></body></html>"""
    page_url = "https://example.com/list/index.html"
    rows = extract_rows(html, [{"name": "link", "selector": "a.link", "attr": "href"}],
                        item_selector="div.card", base_url=page_url)
    assert [r["link"] for r in rows] == [
        "https://example.com/catalog/item-1.html",
        "https://example.com/catalog/item-2.html",
    ]
    assert find_next_url(html, "a[rel=next]", page_url) == (
        "https://example.com/catalog/?page=2")


def test_base_href_relative_to_page_url_in_fetch_pagination():
    def router(req):
        if str(req.url).endswith("/list/index.html"):
            return httpx.Response(200, text="""<html><head><base href="/catalog/"></head>
              <body><div class="card"><a class="link" href="item-1.html">A</a></div>
              <a rel="next" href="page-2.html">下一页</a></body></html>""")
        if str(req.url) == "http://8.8.8.8/catalog/page-2.html":
            return httpx.Response(200, text="""<html><head><base href="/catalog/"></head>
              <body><div class="card"><a class="link" href="item-2.html">B</a></div></body></html>""")
        return httpx.Response(404)

    res = fetch_and_extract(
        {"url_template": "http://8.8.8.8/list/index.html", "item_selector": "div.card",
         "next_selector": "a[rel=next]", "max_pages": 3},
        [{"name": "link", "selector": "a.link", "attr": "href"}],
        client=_client(router), respect_robots=False)
    assert res["ok"] and res["pages"] == 2
    assert [r["link"] for r in res["rows"]] == [
        "http://8.8.8.8/catalog/item-1.html",
        "http://8.8.8.8/catalog/item-2.html",
    ]


def test_extract_rows_skips_thead_even_when_header_cells_are_td():
    from fd_open_data_mcp.user_target import extract_rows

    html = """<table class="list">
      <thead><tr><td>名称</td><td>价格</td></tr></thead>
      <tbody><tr><td>苹果</td><td>3.5</td></tr><tr><td>香蕉</td><td>2.5</td></tr></tbody>
    </table>"""
    rows = extract_rows(html, [{"name": "名称", "col": 0}, {"name": "价格", "col": 1}],
                        item_selector="table.list tr")
    assert [r["名称"] for r in rows] == ["苹果", "香蕉"]
