"""User-target fetch + declarative extraction (self-serve-crawl-intake B 档原语).

B 档的核心执行原语：给一个 target_spec（URL）+ extraction_spec（字段↔选择器），
过目标安全闸 → 逐跳复核定重定向 → 抓取 → 按选择器抽字段，产出可投递的行。

设计取舍
--------
* 抽选用**最小 CSS 子集**（tag / .class / #id / 组合 / [attr=val]），只为把契约
  跑通与可测；生产执行面用 fd-industry-data 的 scrapling 做完整抽选，本模块的
  ``extract_fields`` 是可替换的抽取器。不在这里手搓完整 CSS 引擎。
* 连接用 ``check_target`` 校验过的 IP：``_PinnedBackend`` 在 TCP connect 时把
  目标 host 换成 ``resolved_ips`` 里的 IP（URL 不变，故 Host/SNI/TLS 校验仍按
  原域名），杜绝「校验时公网、连接时重解析到私网」的 DNS 重绑定。经代理的请求
  由 forwarder 自己解析，客户端无从钉 IP。
* httpx 可用（仓库已有），不新增依赖。

ponytail: 新逻辑带测试 ``tests/test_user_target.py``（MockTransport，不出网）。
"""
from __future__ import annotations

import html.parser
import urllib.parse
from typing import Optional

from fd_open_data_mcp.target_safety import (
    check_target, check_redirect, robots_allows,
)

_MAX_REDIRECTS = 5


# ── extraction spec 结构校验（复用「先证可用」纪律的结构面）───────────────────
def validate_extraction_spec(spec) -> None:
    """抽取规格必须非空、每字段有 name 与 selector。空/无区分度即判不可用。

    这是结构门；「会在真实数据上抽到非空且可区分」由执行面的 golden 样本门把关。
    """
    if not spec:
        raise ValueError("extraction_spec is empty")
    seen = set()
    for f in spec:
        if not isinstance(f, dict):
            raise ValueError("each extraction field must be an object")
        name = f.get("name")
        if not name:
            raise ValueError("extraction field missing 'name'")
        if name in seen:
            raise ValueError(f"duplicate extraction field {name!r}")
        seen.add(name)
        if not (f.get("selector") or f.get("const")):
            raise ValueError(f"field {name!r} has neither selector nor const")


# ── 最小选择器引擎 ───────────────────────────────────────────────────────────
class _Element:
    __slots__ = ("tag", "attrs", "classes", "id", "text")

    def __init__(self, tag, attrs):
        self.tag = tag
        self.attrs = attrs
        self.classes = set((attrs.get("class") or "").split())
        self.id = attrs.get("id")
        self.text = []


def _parse_selector(sel: str):
    """解析为 dict(tag,id,classes,attr=(name,val|None))。"""
    tag = sel
    attr = None
    if "[" in sel and sel.endswith("]"):
        tag, rest = sel.split("[", 1)
        inner = rest[:-1]
        if "=" in inner:
            n, v = inner.split("=", 1)
            attr = (n.strip(), v.strip().strip("'\""))
        else:
            attr = (inner.strip(), None)
    el_id = None
    if "#" in tag:
        tag, el_id = tag.split("#", 1)
    classes = set()
    if "." in tag:
        parts = tag.split(".")
        tag, classes = parts[0], set(parts[1:])
    return {"tag": tag or None, "id": el_id, "classes": classes, "attr": attr}


def _matches(el: _Element, q) -> bool:
    if q["tag"] and el.tag != q["tag"]:
        return False
    if q["id"] and el.id != q["id"]:
        return False
    if q["classes"] and not q["classes"].issubset(el.classes):
        return False
    if q["attr"]:
        name, val = q["attr"]
        if name not in el.attrs:
            return False
        if val is not None and el.attrs.get(name) != val:
            return False
    return True


class _Collector(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack: list[_Element] = []
        self.elements: list[_Element] = []

    def handle_starttag(self, tag, attrs):
        el = _Element(tag, dict(attrs))
        self.stack.append(el)
        self.elements.append(el)

    def handle_data(self, data):
        # 追加到栈上每个元素，使祖先元素的文本包含子孙文本（简化 DOM 文本聚合）。
        for el in self.stack:
            el.text.append(data)

    def handle_endtag(self, tag):
        if self.stack and self.stack[-1].tag == tag:
            self.stack.pop()
        else:
            for i in range(len(self.stack) - 1, -1, -1):
                if self.stack[i].tag == tag:
                    del self.stack[i:]
                    break


def _all_text(el: _Element) -> str:
    # 本元素 + 子孙文本：元素在 elements 里按开启顺序，文本已挂在各自元素；
    # 为简单起见取所有「最近一次 publish 的历史」不做 DOM 树重建，改用文档序
    # 收集：由外层在抽到时按元素自身被开启后到闭合之间的文本拼接。
    return " ".join(t.strip() for t in el.text if t.strip())


def extract_fields(html: str, spec) -> dict:
    """按 extraction_spec 抽字段，返回 {name: value}。selector 未命中返回 None。"""
    validate_extraction_spec(spec)
    col = _Collector()
    col.feed(html or "")
    out = {}
    for f in spec:
        if f.get("const") is not None:
            out[f["name"]] = f["const"]
            continue
        q = _parse_selector(f["selector"])
        hit: Optional[_Element] = next(
            (el for el in col.elements if _matches(el, q)), None)
        if hit is None:
            out[f["name"]] = None
        elif f.get("attr"):
            out[f["name"]] = hit.attrs.get(f["attr"])
        else:
            out[f["name"]] = _all_text(hit)
    return out


# ── 抓取 + 逐跳复核定重定向 ─────────────────────────────────────────────────
class _PinnedBackend:
    """httpcore 网络后端：TCP connect 时把校验过的 host 换成定死的 IP。

    只换 connect 目标，URL/Host/SNI 仍是原域名（httpcore 用 origin host 建 TLS
    SNI），所以证书校验、Host 头、代理路径都不变。
    """

    def __init__(self, pins: dict[str, str]):
        from httpcore._backends.sync import SyncBackend
        self._inner = SyncBackend()
        self.pins = pins

    def connect_tcp(self, host, port, timeout=None, local_address=None,
                    socket_options=None):
        return self._inner.connect_tcp(
            self.pins.get(host, host), port, timeout=timeout,
            local_address=local_address, socket_options=socket_options)

    def connect_unix_socket(self, *args, **kwargs):
        return self._inner.connect_unix_socket(*args, **kwargs)

    def sleep(self, seconds):
        self._inner.sleep(seconds)


def _pins_for(url: str, resolved_ips) -> dict[str, str]:
    host = urllib.parse.urlsplit(url).hostname
    if not host or not resolved_ips:
        return {}
    # 优先 IPv4，避免无 IPv6 网络把首跳连挂。
    ipv4 = [ip for ip in resolved_ips if ":" not in ip]
    return {host: (ipv4 or resolved_ips)[0]}


def fetch_and_extract(target_spec: dict, extraction_spec,
                      *, client=None, proxy_client=None,
                      owner_kind=None, owner_id=None,
                      respect_robots: bool = True) -> dict:
    """抓一个用户目标并按规格抽取。返回 ``{"ok", "rows"|"reason", "url"}``。

    ``client`` 是 httpx.Client（测试注入 MockTransport）；``proxy_client`` 给出时
    按 (owner,target) 取出口并注入 httpx。重定向逐跳 `check_redirect` 复核。
    """
    import httpx

    url = (target_spec or {}).get("url_template")
    if not url:
        return {"ok": False, "reason": "no_url", "url": url}
    verdict = check_target(url)
    if not verdict["ok"]:
        return {"ok": False, "reason": verdict["reason"], "url": url}

    own_client = client is None
    pins = _pins_for(url, verdict["resolved_ips"])
    lease = None
    if own_client:
        proxy_url = None
        if proxy_client is not None and owner_kind is not None:
            from fd_open_data_mcp.proxy.egress import (
                acquire_for_owner, egress_source_key,
            )
            host = urllib.parse.urlparse(url).hostname or ""
            source_key = egress_source_key(owner_kind, owner_id, host)
            lease = (source_key, acquire_for_owner(
                proxy_client, owner_kind, owner_id, host))
            proxy_url = getattr(lease[1], "upstream_url", None)
        if proxy_url:
            client = httpx.Client(proxy=proxy_url, follow_redirects=False,
                                  timeout=30.0)
        else:
            import httpcore
            transport = httpx.HTTPTransport()
            # httpx 0.28 不暴露 network_backend 注入口，只能换内部 pool。
            transport._pool = httpcore.ConnectionPool(
                network_backend=_PinnedBackend(pins))
            client = httpx.Client(transport=transport, follow_redirects=False,
                                  timeout=30.0)
    # 未判定即视为传输失败：异常/超时会把电路记成 transient；目标/策略拒绝
    # 记 blocked（出口无过）；成功记 ok。finally 必然 release，D4 熔断才看得见。
    outcome = "transient"
    try:
        current = url
        if respect_robots:
            p = urllib.parse.urlparse(url)
            robots_url = f"{p.scheme}://{p.netloc}/robots.txt"
            try:
                rb = client.get(robots_url)
                if rb.status_code == 200 and not robots_allows(
                        p.path or "/", rb.text):
                    outcome = "blocked"
                    return {"ok": False, "reason": "robots", "url": url}
            except Exception:  # robots 拿不到按放行处理（保守不阻断合法目标）
                pass
        for _ in range(_MAX_REDIRECTS + 1):
            resp = client.get(current)
            if resp.is_redirect:
                nxt = urllib.parse.urljoin(current, resp.headers["location"])
                rv = check_redirect(current, nxt)
                if not rv["ok"]:
                    outcome = "blocked"
                    return {"ok": False, "reason": rv["reason"], "url": nxt}
                pins.update(_pins_for(nxt, rv["resolved_ips"]))
                current = nxt
                continue
            rows = [dict(extract_fields(resp.text, extraction_spec),
                         _url=current)]
            outcome = "ok"
            return {"ok": True, "rows": rows, "url": current}
        outcome = "blocked"
        return {"ok": False, "reason": "too_many_redirects", "url": current}
    finally:
        if lease is not None:
            proxy_client.release(lease[0], lease[1].addr_id,
                                 lease[1].provider, outcome)
        if own_client:
            client.close()
