"""Owner-scoped egress key for self-serve crawl (crawl-egress-isolation 3.1).

出口层（fd-proxy-service）的 ``/acquire`` 以 ``source`` 自由字符串为键，按
``source_provider_routes`` 选上游、按 ``rate_limits`` 限速、按
``circuit:{source}:{unit}`` 记电路。本模块把 (owner_kind, owner_id, target_host)
编码成一个稳定的 source key，使每次抓取落在该 owner/target 自己的出口选择、
限速与电路命名空间里——owner A 的出口被封不连带 B。

真实「选出口 / 限速 / 熔断」在 fd-proxy-service 侧；本模块只负责 key 的确定性
与去风险（避免 owner_id 里的分隔符污染命名空间）。
"""
from __future__ import annotations

import re

_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")
_PREFIX = "intake"


def _sanitize(token: str) -> str:
    # ':' 是电路键的分隔符，绝不能出现在 owner/target 片段里。
    return _UNSAFE.sub("-", token).strip("-") or "_"


def egress_source_key(owner_kind: str, owner_id: str, target_host: str) -> str:
    """(owner, target) → 稳定的出口 source key。

    同一 (owner,target) 永远得到同一个 key，于是路由/限速/电路自动按
    owner+target 隔离；不同 owner 得到不同 key，互不连带。
    """
    return ":".join((
        _PREFIX,
        _sanitize(owner_kind),
        _sanitize(owner_id),
        _sanitize(target_host),
    ))


def acquire_for_owner(proxy_client, owner_kind: str, owner_id: str,
                      target_host: str, *, exclude=None):
    """以 owner/target 的 source key 向出口层 acquire。ships-dark 时返回直连
    哨兵（``upstream_url=None``），与既有行为一致。"""
    key = egress_source_key(owner_kind, owner_id, target_host)
    return proxy_client.acquire(key, exclude=exclude)
