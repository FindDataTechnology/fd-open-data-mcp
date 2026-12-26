"""fd-memory（永忆 / YongYi）HTTP 客户端（ai-native-substrate W4）。

与 ``@finddatatechnology/yongyi-client`` 同一份网络契约（零新依赖，httpx）：

- ``POST {base}/pages``  写一页：Bearer 令牌 + JSON ``{project, title, body, metadata?}``
- ``GET  {base}/digest`` 读摘要：``?project=…&q=…&k=…&budget=…``，Bearer 令牌 → ``{digest}``

配置全部走环境变量，缺一即「未配置」（``config_from_env() is None``）：

- ``FD_MEMORY_URL``       永忆 HTTP 根，例 ``http://127.0.0.1:8787``
- ``FD_MEMORY_TOKEN``     Bearer 令牌（person 令牌即可）
- ``FD_MEMORY_PROJECT``   命名空间，默认 ``fd-open-data``
- ``FD_MEMORY_TIMEOUT_MS`` 出站死线，默认 5000

**降级开放**：没配置 → 调用方跳过（不报错）；已配置但网络/HTTP 失败 → 抛
``MemoryUnavailable``，由调用方吞掉记成 ``memory.ok=False``，绝不把取数/记录本身
拦下来（与 yongyi-client 的契约一致：记忆缺席是段缺席，不是错误）。
"""
from __future__ import annotations

import os
from dataclasses import dataclass

DEFAULT_PROJECT = "fd-open-data"
DEFAULT_TIMEOUT_MS = 5000

ENV_URL = "FD_MEMORY_URL"
ENV_TOKEN = "FD_MEMORY_TOKEN"
ENV_PROJECT = "FD_MEMORY_PROJECT"
ENV_TIMEOUT_MS = "FD_MEMORY_TIMEOUT_MS"


class MemoryUnavailable(RuntimeError):
    """fd-memory 不可达 / 返回非 2xx。调用方应降级开放。"""


@dataclass(frozen=True)
class MemoryConfig:
    url: str
    token: str
    project: str = DEFAULT_PROJECT
    timeout_ms: int = DEFAULT_TIMEOUT_MS


def config_from_env(env: dict | None = None) -> MemoryConfig | None:
    """三个必填（URL / TOKEN / PROJECT 可默认）缺 URL 或 TOKEN → None（未配置）。"""
    e = os.environ if env is None else env
    url = (e.get(ENV_URL) or "").strip().rstrip("/")
    token = (e.get(ENV_TOKEN) or "").strip()
    if not url or not token:
        return None
    project = (e.get(ENV_PROJECT) or "").strip() or DEFAULT_PROJECT
    raw_timeout = (e.get(ENV_TIMEOUT_MS) or "").strip()
    try:
        timeout_ms = int(raw_timeout) if raw_timeout else DEFAULT_TIMEOUT_MS
    except ValueError:
        timeout_ms = DEFAULT_TIMEOUT_MS
    if timeout_ms <= 0:
        timeout_ms = DEFAULT_TIMEOUT_MS
    return MemoryConfig(url=url, token=token, project=project, timeout_ms=timeout_ms)


class MemoryClient:
    """永忆 HTTP 面的最小读写客户端（测试可注入 ``transport``）。"""

    def __init__(self, config: MemoryConfig, *, transport=None):
        self.config = config
        self._transport = transport

    @classmethod
    def from_env(cls, env: dict | None = None, *, transport=None) -> "MemoryClient | None":
        cfg = config_from_env(env)
        return cls(cfg, transport=transport) if cfg is not None else None

    @property
    def available(self) -> bool:
        return True

    def _client(self):
        import httpx

        timeout = self.config.timeout_ms / 1000.0
        if self._transport is not None:
            return httpx.Client(transport=self._transport, timeout=timeout)
        return httpx.Client(timeout=timeout)

    def _headers(self) -> dict:
        return {"authorization": f"Bearer {self.config.token}"}

    def write_page(self, title: str, body: str, *, metadata: dict | None = None,
                   project: str | None = None) -> dict:
        """写一页；失败抛 ``MemoryUnavailable``（调用方降级）。"""
        payload: dict = {
            "project": project or self.config.project,
            "title": title,
            "body": body,
        }
        if metadata:
            payload["metadata"] = metadata
        try:
            with self._client() as client:
                resp = client.post(f"{self.config.url}/pages", json=payload,
                                   headers=self._headers())
        except Exception as exc:  # noqa: BLE001 — httpx 网络异常统一归一
            raise MemoryUnavailable(f"pages: {exc}") from exc
        if resp.status_code // 100 != 2:
            raise MemoryUnavailable(f"pages HTTP {resp.status_code}")
        try:
            return resp.json()
        except ValueError:
            return {}

    def digest(self, query: str = "", *, k: int = 5, budget: int = 1200,
               project: str | None = None) -> str:
        """读该项目的摘要文本；失败抛 ``MemoryUnavailable``。"""
        params = {"project": project or self.config.project, "k": str(k), "budget": str(budget)}
        if query:
            params["q"] = query
        try:
            with self._client() as client:
                resp = client.get(f"{self.config.url}/digest", params=params,
                                  headers=self._headers())
        except Exception as exc:  # noqa: BLE001
            raise MemoryUnavailable(f"digest: {exc}") from exc
        if resp.status_code // 100 != 2:
            raise MemoryUnavailable(f"digest HTTP {resp.status_code}")
        try:
            body = resp.json()
        except ValueError:
            return resp.text
        if isinstance(body, dict):
            return str(body.get("digest") or body.get("block") or "")
        return str(body)