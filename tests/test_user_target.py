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
