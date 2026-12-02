"""目标安全闸负例自证（crawl-target-safety 2.1–2.3）。

每条判据都要有一条「真实会拦住」的负例，而不是只测放行。
"""
from __future__ import annotations

from fd_open_data_mcp.target_safety import (
    check_target, check_redirect, check_url_static, robots_allows,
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


# ── B 档准入：登记时只查 scheme + 字面 IP，域名留待执行前解析 ──────────────────
def test_registration_static_gate_blocks_literals_but_defers_domains():
    # 字面私网/回环/元数据 IP 在登记时就拦，不必等到执行。
    for url, why in (
        ("http://10.0.0.5/a", "ssrf:private"),
        ("http://127.0.0.1/a", "ssrf:loopback"),
        ("http://169.254.169.254/a", "ssrf:metadata"),
    ):
        v = check_url_static(url)
        assert not v["ok"] and v["reason"] == why
    assert check_url_static("file:///etc/passwd")["reason"] == "scheme"
    # 域名不解析：登记阶段放行并标记延后，解析发生在执行前 check_target。
    ok = check_url_static("https://data.example.com/x")
    assert ok["ok"] and ok["resolved_ips"] == [] and ok["deferred_resolution"] is True


def test_link_local_multicast_and_reserved_blocked():
    # B 档用户目标可能指向设备/组播/保留段，全部按 ssrf 拒。
    for ip in ("169.254.1.1", "224.0.0.1", "240.0.0.1", "0.0.0.0", "fd00::1"):
        v = check_target("http://x.test/", resolver=_res([ip]))
        assert not v["ok"] and v["reason"].startswith("ssrf"), (ip, v)
