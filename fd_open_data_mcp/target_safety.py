"""Target admission gate for self-serve crawl intake (crawl-target-safety).

用户能指定陌生 URL 后，第一道闸：在向目标发出任何请求之前，拦住 SSRF、私网/
回环/链路本地/云元数据、非法协议与重定向越权。判定失败 SHALL NOT 发出请求。

设计要点
--------
* **解析一次、连接同一批 IP**：``check_target`` 返回它校验过的 IP 列表，调用方
  连接时 SHALL 用这批 IP（防 DNS 重绑定：校验时公网、连接时重解析到私网）。
  本模块只做判定 + 给出待连接 IP；真正「锁 IP 连接」在 fetch 层接线（task 2.2）。
* **重定向逐跳复核**：``check_redirect`` 对每一跳的目标复用同一判定。
* resolver 可注入，测试不依赖真实 DNS。

ponytail: 新逻辑带负例测试 ``tests/test_target_safety.py``（每条判据要有负例自证）。
"""
from __future__ import annotations

import ipaddress
import socket
from typing import Callable
from urllib.parse import urlparse

ALLOWED_SCHEMES = ("http", "https")

# 云元数据 / 特殊地址的显式黑名单（link-local 已覆盖 169.254.169.254，这里显式
# 列出便于报错口径与审计）。
_METADATA_ADDRS = {
    "169.254.169.254",           # AWS/GCP/Azure/阿里云 IPv4 元数据
    "fd00:ec2::254",             # AWS IPv6 元数据
    "100.100.100.200",           # 阿里云元数据
}

Resolver = Callable[[str], list[str]]


def _default_resolver(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, None)
    ips: list[str] = []
    for family, _, _, _, sockaddr in infos:
        if family in (socket.AF_INET, socket.AF_INET6):
            ip = sockaddr[0]
            if ip not in ips:
                ips.append(ip)
    return ips


def _is_blocked_ip(ip_str: str) -> str | None:
    """返回拒绝原因码，放行返回 None。"""
    try:
        ip = ipaddress.ip_address(ip_str.split("%", 1)[0])  # 去 IPv6 scope id
    except ValueError:
        return "resolve_failed"
    # IPv4-mapped IPv6 归一后再判，防止 ::ffff:127.0.0.1 绕过。
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if str(ip) in _METADATA_ADDRS:
        return "ssrf:metadata"
    # 顺序要紧：新版 ipaddress 把 loopback 也算 private，先判更具体的。
    if ip.is_loopback:
        return "ssrf:loopback"
    if ip.is_link_local:
        return "ssrf:link_local"
    if ip.is_private:
        return "ssrf:private"
    if ip.is_multicast:
        return "ssrf:multicast"
    if ip.is_reserved or ip.is_unspecified:
        return "ssrf:reserved"
    return None


def check_url_static(url: str) -> dict:
    """登记时的轻量判定：只查 scheme 与字面 IP（不解析域名）。

    域名解析放到执行前的 ``check_target``——那一步才把「校验 IP = 连接 IP」锁死，
    登记时解析既会引入 TOCTOU，也拖慢 intake。字面私网/元数据 IP 这里就拦。
    """
    parsed = urlparse(url)
    if parsed.scheme not in ALLOWED_SCHEMES:
        return {"ok": False, "reason": "scheme", "resolved_ips": [], "url": url}
    host = parsed.hostname or ""
    try:
        literal = ipaddress.ip_address(host.split("%", 1)[0])
        why = _is_blocked_ip(str(literal))
        if why:
            return {"ok": False, "reason": why, "resolved_ips": [str(literal)],
                    "url": url}
    except ValueError:
        pass
    return {"ok": True, "reason": None, "resolved_ips": [], "url": url,
            "deferred_resolution": True}


def check_target(url: str, *, resolver: Resolver | None = None) -> dict:
    """判定一个目标 URL 是否可抓。

    返回 ``{"ok": bool, "reason": str|None, "resolved_ips": [str], "url": url}``。
    ``ok=True`` 时 ``resolved_ips`` 是**校验过的连接 IP 集**——调用方连接 SHALL
    使用这批 IP，而不是重新解析。
    """
    parsed = urlparse(url)
    if parsed.scheme not in ALLOWED_SCHEMES:
        return {"ok": False, "reason": "scheme", "resolved_ips": [], "url": url}
    host = parsed.hostname
    if not host:
        return {"ok": False, "reason": "resolve_failed", "resolved_ips": [], "url": url}
    # 直接给 IP 的目标无需解析
    try:
        literal = ipaddress.ip_address(host.split("%", 1)[0])
        ips = [str(literal)]
    except ValueError:
        try:
            ips = (resolver or _default_resolver)(host)
        except OSError:
            return {"ok": False, "reason": "resolve_failed", "resolved_ips": [], "url": url}
    if not ips:
        return {"ok": False, "reason": "resolve_failed", "resolved_ips": [], "url": url}
    # 任一枚举 IP 命中黑名单即拒绝（不允许「混着公网 IP」放行私网）
    for ip in ips:
        why = _is_blocked_ip(ip)
        if why:
            return {"ok": False, "reason": why, "resolved_ips": ips, "url": url}
    return {"ok": True, "reason": None, "resolved_ips": ips, "url": url}


def check_redirect(from_url: str, to_url: str, *, resolver: Resolver | None = None) -> dict:
    """重定向逐跳复核：每一跳目标都过同一判定。"""
    verdict = check_target(to_url, resolver=resolver)
    verdict["from_url"] = from_url
    return verdict


def robots_allows(path: str, robots_txt: str, *, user_agent: str = "*") -> bool:
    """最简 robots 解析：命中 ``Disallow`` 前缀即禁止。

    这是**保守近似**，不是完整 RFC 9309 实现——够拦住明显的「禁抓」声明；
    复杂规则（通配、allow 覆盖）由接线时的成熟库兜底，本函数只挡第一道。
    """
    if not robots_txt:
        return True
    current_agents: list[str] = []
    active = False
    for raw in robots_txt.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        key, val = line.split(":", 1)
        key, val = key.strip().lower(), val.strip()
        if key == "user-agent":
            current_agents = [val.lower()]
            active = user_agent.lower() == val.lower() or val == "*"
        elif key == "disallow" and active:
            if val and path.startswith(val):
                return False
    return True
