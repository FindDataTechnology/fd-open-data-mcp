"""口径约定（ai-native-substrate W4）：一次记下，下次取数生效。

- **本地真源**：``<layers_root>/conventions.jsonl``（append-only；同 concept 取最后
  一条；``FD_CONVENTIONS_LEDGER`` 可覆盖路径）。
- **镜像到永忆**：有 fd-memory 配置（``memory_client.config_from_env()``）时顺手写一页
  ``口径约定 <concept>``；镜像失败不影响本地记录（degrade open，返回 ``memory.ok=False``）。
- **生效面**：``query_concept(..., conventions=ConventionStore())`` 把约定套进
  ``QueryEnvelope``：

  ================  ======================  ===========================================
  kind              params                  生效方式
  ================  ======================  ===========================================
  prefer_dataset    {"dataset_id": "..."}   在已 review 的绑定里选 dataset_id 匹配的那个；
                                            没有匹配 → 不生效（applied=False + reason）
  round             {"digits": 2}           rows 的数值 value 四舍五入（None/非数值不动）
  note              {}                      只随信封回显（advisory，applied=False）
  ================  ======================  ===========================================

  信封字段 ``conventions: [{id, kind, note, applied, reason, recorded_at, source_ref}]``。
- **幂等**：同 concept 最新一条与本次完全相同（kind/params/note/source_ref）→ 不追加，
  返回原记录（带 ``unchanged=True``）——重复调用不产生重复行。
"""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

CONVENTIONS_LEDGER_ENV = "FD_CONVENTIONS_LEDGER"
_LAYERS_ROOT_ENV = "FD_LAYERS_ROOT"

KINDS = ("note", "prefer_dataset", "round")


def conventions_path(root=None) -> Path:
    env = (os.environ.get(CONVENTIONS_LEDGER_ENV) or "").strip()
    if env:
        return Path(env).expanduser()
    if root is not None:
        return Path(root).expanduser() / "conventions.jsonl"
    layers = Path(os.environ.get(_LAYERS_ROOT_ENV) or "~/.finddata/layers").expanduser()
    return layers / "conventions.jsonl"


def _iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _validate(kind: str, params) -> dict:
    if kind not in KINDS:
        raise ValueError(f"convention kind must be one of {KINDS}, got {kind!r}")
    params = dict(params or {})
    if kind == "prefer_dataset":
        dataset_id = str(params.get("dataset_id") or "").strip()
        if not dataset_id:
            raise ValueError("prefer_dataset convention needs params.dataset_id")
        return {"dataset_id": dataset_id}
    if kind == "round":
        digits = params.get("digits")
        if isinstance(digits, bool) or not isinstance(digits, int) or not (0 <= digits <= 8):
            raise ValueError("round convention needs params.digits as an int in 0..8")
        return {"digits": digits}
    return params  # note: 任意附加键原样保留（advisory）


def _read_all(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue  # 坏行不拖垮整个账本
        if isinstance(row, dict):
            out.append(row)
    return out


def _memory_body(record: dict) -> str:
    lines = [
        f"concept: {record['concept']}",
        f"kind: {record['kind']}",
        f"params: {json.dumps(record.get('params') or {}, ensure_ascii=False, sort_keys=True)}",
        f"note: {record.get('note') or ''}",
    ]
    if record.get("source_ref"):
        lines.append(f"source_ref: {record['source_ref']}")
    lines.append(f"recorded_at: {record['recorded_at']}")
    return "\n".join(lines)


class ConventionStore:
    """口径约定的追加账本 + 永忆镜像（``memory`` 可注入，默认按 env 懒建）。"""

    def __init__(self, root=None, *, path=None, memory=None):
        self.path = Path(path) if path is not None else conventions_path(root)
        self._memory = memory

    # -- reads --
    def get(self, concept: str) -> dict | None:
        name = (concept or "").strip()
        if not name:
            return None
        latest = None
        for row in _read_all(self.path):
            if row.get("concept") == name:
                latest = row
        return latest

    def list(self) -> list[dict]:
        latest: dict[str, dict] = {}
        for row in _read_all(self.path):
            c = row.get("concept")
            if c:
                latest[c] = row
        return [latest[c] for c in sorted(latest)]

    # -- write --
    def record(self, concept: str, note: str = "", *, kind: str = "note",
               params: dict | None = None, source_ref: str | None = None,
               recorded_by: str | None = None) -> dict:
        name = (concept or "").strip()
        if not name:
            raise ValueError("concept 不能为空")
        params = _validate(kind, params)
        note = (note or "").strip()
        if kind == "note" and not note:
            raise ValueError("note-kind convention needs a non-empty note")
        latest = self.get(name)
        if (latest and latest.get("kind") == kind and (latest.get("params") or {}) == params
                and (latest.get("note") or "") == note
                and (latest.get("source_ref") or None) == (source_ref or None)):
            return {**latest, "unchanged": True}
        record = {
            "id": f"cv_{uuid.uuid4().hex[:8]}",
            "concept": name,
            "kind": kind,
            "params": params,
            "note": note,
            "source_ref": source_ref,
            "recorded_by": recorded_by,
            "recorded_at": _iso_now(),
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        return {**record, "memory": self._mirror(record)}

    def _mirror(self, record: dict) -> dict:
        client = self._memory
        if client is None:
            try:
                from fd_open_data_mcp.memory_client import MemoryClient

                client = MemoryClient.from_env()
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "reason": f"memory_init_failed: {exc}"}
        if client is None:
            return {"ok": False, "reason": "memory_not_configured"}
        try:
            from fd_open_data_mcp.memory_client import MemoryUnavailable

            try:
                client.write_page(
                    f"口径约定 {record['concept']}",
                    _memory_body(record),
                    metadata={"kind": "convention", "concept": record["concept"],
                              "convention_id": record["id"]},
                )
                return {"ok": True}
            except MemoryUnavailable as exc:
                return {"ok": False, "reason": str(exc)}
        except Exception as exc:  # noqa: BLE001 — 镜像永不拦记录
            return {"ok": False, "reason": f"memory_error: {exc}"}


def select_binding(convention: dict | None, bindings: list) -> tuple[int, bool, str | None]:
    """``prefer_dataset`` → 选 dataset_id 匹配的绑定 → ``(索引, applied, reason)``。

    其它 kind / 没有约定 → ``(0, False, None)``（保持默认绑定，由 rows 那半步定 applied）。
    """
    if not convention or convention.get("kind") != "prefer_dataset":
        return 0, False, None
    want = (convention.get("params") or {}).get("dataset_id")
    for i, b in enumerate(bindings):
        if getattr(b, "dataset_id", None) == want:
            return i, True, None
    return 0, False, "dataset_not_bound"


def apply_rows(convention: dict | None, rows: list[dict]) -> tuple[list[dict], bool, str | None]:
    """``round`` → 数值四舍五入；``note`` → advisory；None → 原样。"""
    if not convention:
        return rows, False, None
    kind = convention.get("kind")
    if kind == "round":
        digits = int((convention.get("params") or {}).get("digits", 2))
        out: list[dict] = []
        for r in rows:
            row = dict(r)
            v = row.get("value")
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                row["value"] = round(v, digits)
            out.append(row)
        return out, True, None
    return rows, False, "advisory"  # note / 未知 kind：只回显不改数


def convention_summary(convention: dict, *, applied: bool, reason: str | None) -> dict:
    """信封里回显的一条约定摘要。"""
    return {
        "id": convention.get("id"),
        "kind": convention.get("kind"),
        "note": convention.get("note"),
        "applied": bool(applied),
        "reason": reason,
        "recorded_at": convention.get("recorded_at"),
        "source_ref": convention.get("source_ref"),
    }