"""目标安全闸负例自证（crawl-target-safety 2.1–2.3）。

每条判据都要有一条「真实会拦住」的负例，而不是只测放行。
"""
from __future__ import annotations

from fd_open_data_mcp.target_safety import (
    check_target, check_redirect, robots_allows,
)


def _res(fake):
    return lambda host: fake


def test_public_target_passes():
    v = check_target("https://example.com/data", resolver=_res(["93.184.216.34"]))
    assert v["ok"] and v["resolved_ips"] == ["93.184.216.34"]


def test_private_and_loopback_blocked():
    assert check_target("http://x.test/", resolver=_res(["10.0.0.5"]))["reason"].startswith("ssrf")
    assert check_target("http://x.test/", resolver=_res(["127.0.0.1"]))["reason"] == "ssrf:loopback"
    assert check_target("http://x.test/", resolver=_res(["192.168.1.1"]))["reason"] == "ssrf:private"


def test_metadata_endpoint_blocked():
    v = check_target("http://169.254.169.254/latest/meta-data/")
    assert not v["ok"] and v["reason"].startswith("ssrf")


def test_literal_ip_no_resolution():
    v = check_target("http://8.8.8.8/")
    assert v["ok"] and v["resolved_ips"] == ["8.8.8.8"]
    v2 = check_target("http://127.0.0.1/")
    assert not v2["ok"]


def test_ipv4_mapped_loopback_blocked():
    v = check_target("http://x.test/", resolver=_res(["::ffff:127.0.0.1"]))
    assert not v["ok"] and v["reason"].startswith("ssrf")


def test_mixed_public_private_rejected():
    # 域名同时解析到公网 + 私网，必须拒绝（不允许混着放行）
    v = check_target("http://x.test/", resolver=_res(["93.184.216.34", "10.0.0.9"]))
    assert not v["ok"]


def test_scheme_blocked():
    for bad in ("file:///etc/passwd", "gopher://x.test/", "ftp://x.test/"):
        assert check_target(bad)["reason"] == "scheme"


def test_redirect_to_private_blocked():
    v = check_redirect("https://ok.test/", "http://internal.test/",
                       resolver=_res(["10.1.2.3"]))
    assert not v["ok"] and v["reason"].startswith("ssrf")


def test_resolve_failure():
    def boom(host):
        raise OSError("no dns")
    assert check_target("https://nope.test/", resolver=boom)["reason"] == "resolve_failed"


def test_robots_disallow():
    robots = "User-agent: *\nDisallow: /private\n"
    assert robots_allows("/private/x", robots) is False
    assert robots_allows("/public", robots) is True
    assert robots_allows("/private", "") is True  # 无 robots = 放行
