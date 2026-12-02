"""Owner-scoped egress key (crawl-egress-isolation 3.1)."""
from __future__ import annotations

from fd_open_data_mcp.proxy.egress import egress_source_key, acquire_for_owner


def test_key_is_stable_and_owner_scoped():
    k1 = egress_source_key("internal", "team-a", "example.com")
    k2 = egress_source_key("internal", "team-a", "example.com")
    assert k1 == k2
    assert egress_source_key("internal", "team-b", "example.com") != k1
    assert egress_source_key("wire", "c1", "example.com") != \
        egress_source_key("internal", "c1", "example.com")
    # 目标维度也隔离：同 owner 不同目标各自路由/限速/熔断，互不连带。
    assert egress_source_key("internal", "team-a", "a.example") != \
        egress_source_key("internal", "team-a", "b.example")


def test_key_strips_separators():
    # owner_id / host 里的 ':' 不能污染电路键命名空间
    k = egress_source_key("wire", "c:1/x", "a:b.com")
    assert k.count(":") == 3            # 只有 intake:kind:owner:host 三段分隔
    assert "c-1-x" in k and "a-b.com" in k


def test_acquire_passes_owner_key():
    seen = {}

    class FakeClient:
        def acquire(self, source, exclude=None):
            seen["source"] = source
            seen["exclude"] = exclude
            return "ACQ"

    out = acquire_for_owner(FakeClient(), "internal", "team-a", "example.com",
                            exclude=[7])
    assert out == "ACQ"
    assert seen["source"] == egress_source_key("internal", "team-a", "example.com")
    assert seen["exclude"] == [7]


def test_ships_dark_returns_direct_sentinel(monkeypatch):
    # 无 forwarder（本地/测试）时出口层返回直连哨兵，B 档行为与 pre-proxy 一致。
    monkeypatch.delenv("FD_PROXY_FORWARDER", raising=False)
    from fd_open_data_mcp.proxy.injection import proxy_client

    acq = proxy_client.acquire(
        egress_source_key("wire", "c1", "example.com"))
    assert acq.upstream_url is None and acq.addr_id is None


def test_fetch_acquires_owner_scoped_source(monkeypatch):
    """B 档执行面按 (owner,target) 向出口层取出口，而不是共享 source。"""
    import httpx

    from fd_open_data_mcp import user_target
    from fd_open_data_mcp.proxy.injection import Acquisition

    seen = {}

    class FakeProxyClient:
        def acquire(self, source, exclude=None):
            seen["source"] = source
            return Acquisition(upstream_url=None, addr_id=None, provider=None)

        def release(self, source, addr_id, provider, outcome):
            seen["released"] = outcome

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def get(self, url):
            return httpx.Response(200, text='<span id="p">9</span>')

        def close(self):
            pass

    monkeypatch.setattr(httpx, "Client", FakeClient)
    res = user_target.fetch_and_extract(
        {"url_template": "http://8.8.8.8/page"},
        [{"name": "p", "selector": "#p"}],
        proxy_client=FakeProxyClient(), owner_kind="wire", owner_id="c1",
        respect_robots=False)
    assert res["ok"] and res["rows"][0]["p"] == "9"
    assert seen["source"] == egress_source_key("wire", "c1", "8.8.8.8")
