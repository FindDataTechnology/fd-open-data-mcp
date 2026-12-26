"""进程内指标 + 事件账本（ai-native-substrate W4）。

- **指标**：无依赖的最小 registry——``counter(name, labels, amount)`` /
  ``observe(name, labels, seconds)``，``render_prometheus()`` 输出 Prometheus 文本。
  挂点：``AuthzMiddleware.on_call_tool``（每次工具调用 outcome / 时长）。
- **事件**：``emit_event(event_type, **fields)`` 往 ``<layers_root>/events.jsonl``
  追一行（``FD_EVENT_LEDGER`` 覆盖）；写不进去不抛（degrade open）。
- **HTTP**：``GET /metrics``（``register_metrics_route(mcp)`` 挂 custom_route）——
  只含聚合计数（工具名 + outcome + 耗时），无入参/无数据内容；已在 server 的
  免鉴权路径表里（同 /.well-known/line-manifest.json）。

命名约定（Prometheus 文本）::

    # TYPE fd_open_data_mcp_tool_calls_total counter
    fd_open_data_mcp_tool_calls_total{tool="dataset_query",outcome="ok"} 3
    # TYPE fd_open_data_mcp_tool_duration_seconds summary
    fd_open_data_mcp_tool_duration_seconds_sum{tool="dataset_query"} 0.0123
    fd_open_data_mcp_tool_duration_seconds_count{tool="dataset_query"} 3
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

METRICS_PATH = "/metrics"
EVENT_LEDGER_ENV = "FD_EVENT_LEDGER"
_LAYERS_ROOT_ENV = "FD_LAYERS_ROOT"

_LOCK = threading.Lock()
_FAMILIES: dict[str, dict] = {}  # name -> {"kind": "counter"|"summary", "series": {labels_key: value}}


def _labels_key(labels: dict | None) -> tuple[tuple[str, str], ...]:
    if not labels:
        return ()
    return tuple(sorted((str(k), str(v)) for k, v in labels.items() if v is not None))


def _family(name: str, kind: str) -> dict:
    fam = _FAMILIES.get(name)
    if fam is None:
        fam = {"kind": kind, "series": {}}
        _FAMILIES[name] = fam
    elif fam["kind"] != kind:
        raise ValueError(f"metric {name!r} already registered as {fam['kind']}, not {kind}")
    return fam


def counter(name: str, labels: dict | None = None, amount: float = 1.0) -> None:
    """单调计数器（Prometheus counter）。"""
    fam = _family(name, "counter")
    key = _labels_key(labels)
    with _LOCK:
        fam["series"][key] = float(fam["series"].get(key, 0.0)) + float(amount)


def observe(name: str, labels: dict | None = None, seconds: float = 0.0) -> None:
    """观测值（Prometheus summary：只出 ``_sum`` / ``_count``）。"""
    fam = _family(name, "summary")
    key = _labels_key(labels)
    with _LOCK:
        cell = fam["series"].get(key) or {"sum": 0.0, "count": 0}
        cell["sum"] = float(cell["sum"]) + float(seconds)
        cell["count"] = int(cell["count"]) + 1
        fam["series"][key] = cell


def reset() -> None:
    """清空 registry（测试用）。"""
    with _LOCK:
        _FAMILIES.clear()


def snapshot() -> dict:
    with _LOCK:
        return {
            name: {
                "kind": fam["kind"],
                "series": {"&".join(f"{lk}={lv}" for lk, lv in k) or "(none)":
                           (dict(v) if isinstance(v, dict) else v)
                           for k, v in fam["series"].items()},
            }
            for name, fam in _FAMILIES.items()
        }


def _escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _fmt_labels(key: tuple[tuple[str, str], ...]) -> str:
    if not key:
        return ""
    inner = ",".join(f'{k}="{_escape_label(v)}"' for k, v in key)
    return "{" + inner + "}"


def render_prometheus() -> str:
    """渲染成 Prometheus 文本暴露格式（稳定排序，便于 diff）。"""
    lines: list[str] = []
    with _LOCK:
        for name in sorted(_FAMILIES):
            fam = _FAMILIES[name]
            series = fam["series"]
            if fam["kind"] == "counter":
                lines.append(f"# TYPE {name} counter")
                for key in sorted(series):
                    lines.append(f"{name}{_fmt_labels(key)} {series[key]:g}")
            else:  # summary: _sum + _count
                lines.append(f"# TYPE {name} summary")
                for key in sorted(series):
                    cell = series[key]
                    lines.append(f"{name}_sum{_fmt_labels(key)} {cell['sum']:g}")
                    lines.append(f"{name}_count{_fmt_labels(key)} {cell['count']}")
    return "\n".join(lines) + ("\n" if lines else "")


# ── 事件账本 ─────────────────────────────────────────────────────────────────
def events_ledger_path(ledger=None) -> Path:
    if ledger is not None:
        return Path(ledger).expanduser()
    env = (os.environ.get(EVENT_LEDGER_ENV) or "").strip()
    if env:
        return Path(env).expanduser()
    layers = Path(os.environ.get(_LAYERS_ROOT_ENV) or "~/.finddata/layers").expanduser()
    return layers / "events.jsonl"


def emit_event(event_type: str, *, ledger=None, **fields) -> dict:
    """往事件账本追一行；返回记录本身（写失败也不抛，调用方保业务）。"""
    record = {"ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
              "event": event_type}
    record.update(fields)
    try:
        path = events_ledger_path(ledger)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True, default=str) + "\n")
    except OSError:
        pass
    return record


def read_events(*, ledger=None, limit: int = 100) -> list[dict]:
    path = events_ledger_path(ledger)
    if not path.exists():
        return []
    lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    return [json.loads(ln) for ln in lines[-max(1, int(limit)):]]


# ── HTTP: GET /metrics ───────────────────────────────────────────────────────
def register_metrics_route(mcp) -> None:
    """把 ``GET /metrics`` 挂到 FastMCP 的 HTTP 面（stdio 无 HTTP，跳过）。"""
    if not hasattr(mcp, "custom_route"):
        return
    from starlette.responses import Response

    @mcp.custom_route(METRICS_PATH, methods=["GET"])
    async def metrics_endpoint(_request):  # noqa: ANN001 - ASGI boundary
        return Response(content=render_prometheus(), media_type="text/plain; version=0.0.4; charset=utf-8")


def time_call() -> float:
    """给调用点用的起跑线（秒）；配合 ``observe_tool_call`` 算耗时。"""
    return time.monotonic()


def record_tool_call(tool: str, outcome: str, *, duration_s: float | None = None) -> None:
    """工具调用计数 + 耗时（``AuthzMiddleware.on_call_tool`` 的挂点）。"""
    counter("fd_open_data_mcp_tool_calls_total", {"tool": tool or "(unknown)", "outcome": outcome})
    if duration_s is not None:
        observe("fd_open_data_mcp_tool_duration_seconds", {"tool": tool or "(unknown)"}, duration_s)