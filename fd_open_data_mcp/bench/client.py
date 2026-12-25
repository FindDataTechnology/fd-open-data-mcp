"""知验台 machine 面上报客户端（ai-native-substrate W2）。

只做一件事：把一个本地 verdict 变成 bench `POST /api/v1/distribution/{domain}/verdicts`
的请求体并发出去（`X-Consumer-Token`，身份来自凭据而非请求体）。

配置（全 env，缺一即视为"未配置"，本地账本照常落）：
  FD_BENCH_URL                 知验台根地址，如 ``http://bench.internal``
  FD_BENCH_DOMAIN              数据线在知验台登记的域 key（distribution domain）
  FD_BENCH_CONSUMER_TOKEN      该域的 fleet consumer token（明文只进 header，不进日志）
  FD_BENCH_RULING_DOMAIN_PATH  判定依据标准的层级路径（缺省 = domain）

不上报成功的形态（网络错 / 4xx / 5xx）原样返回 ``{"reported": false, ...}``，
绝不抛：上报是记账，不能打断本地判定与取数。
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

ENV_BENCH_URL = "FD_BENCH_URL"
ENV_BENCH_DOMAIN = "FD_BENCH_DOMAIN"
ENV_BENCH_TOKEN = "FD_BENCH_CONSUMER_TOKEN"
ENV_BENCH_RULING_PATH = "FD_BENCH_RULING_DOMAIN_PATH"

_HTTP_POST = Callable[[str, dict, dict], "tuple[int, Any]"]


@dataclass(frozen=True)
class BenchConfig:
    url: str
    domain: str
    consumer_token: str
    ruling_domain_path: str


def bench_config_from_env() -> BenchConfig | None:
    url = os.environ.get(ENV_BENCH_URL, "").strip().rstrip("/")
    domain = os.environ.get(ENV_BENCH_DOMAIN, "").strip()
    token = os.environ.get(ENV_BENCH_TOKEN, "").strip()
    if not (url and domain and token):
        return None
    return BenchConfig(
        url=url,
        domain=domain,
        consumer_token=token,
        ruling_domain_path=os.environ.get(ENV_BENCH_RULING_PATH, "").strip() or domain,
    )


def _maybe_json(raw: str) -> Any:
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return raw


def _urllib_post(url: str, payload: dict, headers: dict, timeout: float = 10.0) -> tuple[int, Any]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - configured URL
            return resp.status, _maybe_json(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace") if exc.fp is not None else ""
        return exc.code, _maybe_json(raw)


def verdict_to_machine_payload(verdict: dict, *, ruling_domain_path: str) -> dict:
    """本地 verdict → bench machine 面的写请求体。

    字段对齐 `law-bench/src/web/routes/distribution.py::record_verdict` 的校验：
    subject_kind / subject_key / subject_version / ruler_kind / ruler_key /
    ruler_digest / ruling_domain_path / gate / outcome。**不传 source**——身份来自凭据。
    """
    return {
        "subject_kind": verdict["subject_kind"],
        "subject_key": verdict["subject_key"],
        "subject_version": verdict["subject_version"],
        "ruler_kind": verdict["ruler_kind"],
        "ruler_key": verdict["ruler_key"],
        "ruler_digest": verdict["ruler_digest"],
        "ruling_domain_path": ruling_domain_path,
        "gate": verdict["gate"],
        "outcome": verdict["outcome"],
    }


class BenchMachineClient:
    """One HTTP POST per verdict. `http_post` is injectable for tests."""

    def __init__(self, config: BenchConfig, *, http_post: _HTTP_POST | None = None) -> None:
        self.config = config
        self._http_post = http_post or _urllib_post

    def verdicts_url(self) -> str:
        return f"{self.config.url}/api/v1/distribution/{self.config.domain}/verdicts"

    def report_verdict(self, verdict: dict) -> dict:
        payload = verdict_to_machine_payload(
            verdict, ruling_domain_path=self.config.ruling_domain_path
        )
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Consumer-Token": self.config.consumer_token,
        }
        try:
            status, body = self._http_post(self.verdicts_url(), payload, headers)
        except Exception as exc:  # noqa: BLE001 - bookkeeping must never fail the call
            return {"reported": False, "error": f"{type(exc).__name__}: {exc}"}
        ok = 200 <= int(status) < 300
        out: dict[str, Any] = {"reported": ok, "status": int(status), "url": self.verdicts_url()}
        if ok:
            run = (body or {}).get("verdict") if isinstance(body, dict) else None
            out["verdict_run_id"] = run.get("run_id") if isinstance(run, dict) else None
        else:
            out["error"] = body
        return out


def client_from_env(*, http_post: _HTTP_POST | None = None) -> BenchMachineClient | None:
    cfg = bench_config_from_env()
    if cfg is None:
        return None
    return BenchMachineClient(cfg, http_post=http_post)