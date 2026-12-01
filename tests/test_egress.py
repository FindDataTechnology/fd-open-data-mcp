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
