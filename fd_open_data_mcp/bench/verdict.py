"""数据线信任层：尺子（ruler）→ 判定（verdict）→ 本地追加账本 → 信封 trust 块。

三段互不耦合：

1. **尺子**（`fd_open_data_mcp/bench/rulers.yaml`）：`{key, title, criteria[{id,title,check}]}`。
   `ruler_digest` 与 bench 的 `rubric_ruler` 同一份 canonical-JSON 口径：
   `{"name": key, "criteria": [{"id","title","guidance"}]}` → sha256 hex。
   改判据（含参数）→ digest 变 → 旧判定自动不可比（只追加、不改旧账）。
2. **判定**（`evaluate_dataset`）：吃 `layers.health.health_one` 的行，逐判据给
   `ok ∈ {true,false,null}`（null = 判不了，比如 freshness.state=unknown）；结论
   `outcome ∈ pass | fail | inconclusive`（bench 闭集；有 false → fail；无 false 有
   null → inconclusive）。未知的判据 kind 一律按 null（fail-closed，不瞎通过）。
   字段对齐 bench verdict 身份：subject_kind="dataset" / subject_key=dataset_id /
   subject_version=version / ruler_kind="rubric" / ruler_key / ruler_digest /
   gate="all-pass" / outcome。
3. **落地**：
   - `VerdictLedger`：JSONL 追加账本，默认 `<layers_root>/verdicts.jsonl`，
     `FD_VERDICT_LEDGER` 覆盖（显式 path 优先）；
   - 配了 `FD_BENCH_URL` / `FD_BENCH_DOMAIN` / `FD_BENCH_CONSUMER_TOKEN` 时再经
     `bench.client.BenchMachineClient` 上报知验台 machine 面（不上报成功不影响本地账）；
   - `trust_block()`：`QueryEnvelope.trust` 的形状——`verdict ∈ pass|fail|inconclusive|
     stale|unverified`（stale = 最近一次判定针对的是旧版本；unverified = 还没有判定）。
"""
from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from fd_open_data_mcp.bench.client import BenchMachineClient, client_from_env
from fd_open_data_mcp.layers.contracts import canonical_json, sha256_hex, utc_now_iso
from fd_open_data_mcp.layers.stores import layers_root

RULERS_PATH = Path(__file__).resolve().parent / "rulers.yaml"
RULERS_SCHEMA = "fd-data-rulers/v1"
VERDICT_SCHEMA = "fd-data-verdict/v1"

#: bench 的 gate 闭集是 ("no-worse","regression","all-pass","calibrated")；
#: 数据线只用「所有判据全过」这一道闸。
GATES = ("all-pass",)
OUTCOMES = ("pass", "fail", "inconclusive")

ENV_RULER = "FD_BENCH_RULER"
ENV_LEDGER = "FD_VERDICT_LEDGER"
DEFAULT_RULER_KEY = "dataset.default"

_LEDGER_LOCK = threading.Lock()


# ── 尺子 ─────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Ruler:
    key: str
    title: str
    criteria: tuple[dict, ...]  # {id, title, check{kind,...}, guidance}
    extends: str | None = None

    def payload(self) -> dict:
        """bench `rubric_ruler` 的同形 payload（digest 只认它）。"""
        return {
            "name": self.key,
            "criteria": [
                {"id": c["id"], "title": c["title"], "guidance": c["guidance"]}
                for c in self.criteria
            ],
        }

    @property
    def digest(self) -> str:
        return sha256_hex(canonical_json(self.payload()))


def ruler_digest(ruler: Ruler) -> str:
    return ruler.digest


def _ruler_from_doc(doc: dict, path: Path) -> dict[str, Ruler]:
    if doc.get("schema") != RULERS_SCHEMA:
        raise ValueError(f"{path}: schema 不是 {RULERS_SCHEMA!r}（got {doc.get('schema')!r}）")
    raw_rulers = doc.get("rulers")
    if not isinstance(raw_rulers, list) or not raw_rulers:
        raise ValueError(f"{path}: rulers 必须是非空列表")

    raw_by_key: dict[str, dict] = {}
    for raw in raw_rulers:
        key = raw.get("key")
        if not isinstance(key, str) or not key.strip():
            raise ValueError(f"{path}: ruler 缺少 key")
        if key in raw_by_key:
            raise ValueError(f"{path}: ruler key 重复: {key}")
        raw_by_key[key] = raw

    resolving: set[str] = set()

    def build(key: str) -> Ruler:
        if key in resolving:
            raise ValueError(f"{path}: ruler extends 成环: {key}")
        resolving.add(key)
        raw = raw_by_key[key]
        criteria: list[dict] = []
        extends = raw.get("extends")
        if extends:
            if extends not in raw_by_key:
                raise ValueError(f"{path}: ruler {key} extends 不存在的 {extends!r}")
            criteria.extend(build(extends).criteria)
        for c in raw.get("criteria") or []:
            cid = c.get("id")
            title = c.get("title")
            check = c.get("check")
            if not isinstance(cid, str) or not cid or not isinstance(title, str) or not title:
                raise ValueError(f"{path}: ruler {key} 的判据缺少 id/title")
            if not isinstance(check, dict) or not isinstance(check.get("kind"), str):
                raise ValueError(f"{path}: ruler {key} 判据 {cid} 缺少 check.kind")
            if any(prev["id"] == cid for prev in criteria):
                raise ValueError(f"{path}: ruler {key} 判据 id 重复: {cid}")
            criteria.append(
                {"id": cid, "title": title, "check": check, "guidance": canonical_json(check)}
            )
        if not criteria:
            raise ValueError(f"{path}: ruler {key} 没有任何判据")
        resolving.discard(key)
        return Ruler(key=key, title=str(raw.get("title") or key), criteria=tuple(criteria),
                     extends=extends)

    return {key: build(key) for key in raw_by_key}


def load_rulers(path: str | os.PathLike | None = None) -> dict[str, Ruler]:
    import yaml

    p = Path(path) if path is not None else RULERS_PATH
    doc = yaml.safe_load(p.read_text(encoding="utf-8"))
    if not isinstance(doc, dict):
        raise ValueError(f"{p}: rulers.yaml 顶层必须是映射")
    return _ruler_from_doc(doc, p)


def default_ruler_key() -> str:
    return os.environ.get(ENV_RULER, "").strip() or DEFAULT_RULER_KEY


def get_ruler(key: str | None = None) -> Ruler:
    rulers = load_rulers()
    k = (key or default_ruler_key()).strip()
    if k not in rulers:
        raise KeyError(f"未知 ruler: {k}（可用: {sorted(rulers)}）")
    return rulers[k]


# ── 判据执行器（kind → (check, health) → (ok|None, detail)）──────────────────


def _chk_state_ok(check: dict, h: dict) -> tuple[bool | None, str]:
    state = h.get("state")
    if not isinstance(state, str) or not state:
        return None, "health.state 缺失，判不了"
    return state == "ok", f"state={state}"


def _chk_quality_ok(check: dict, h: dict) -> tuple[bool | None, str]:
    q = h.get("quality")
    if not isinstance(q, dict):
        return None, "health.quality 缺失，判不了"
    ok = bool(q.get("ok"))
    failed = q.get("failed") or []
    return ok, f"quality.ok={ok}" + (f"; failed={failed}" if failed else "")


def _chk_freshness_fresh(check: dict, h: dict) -> tuple[bool | None, str]:
    f = h.get("freshness") or {}
    state = f.get("state")
    if state == "fresh":
        return True, f"lag_days={f.get('lag_days')} ≤ slack_days={f.get('slack_days')}"
    if state == "stale":
        return False, f"lag_days={f.get('lag_days')} > slack_days={f.get('slack_days')}"
    return None, f"freshness.state={state!r}，判不了"


def _chk_rows_min(check: dict, h: dict) -> tuple[bool | None, str]:
    n = h.get("rows_count")
    if not isinstance(n, int) or isinstance(n, bool):
        return None, "health.rows_count 缺失，判不了"
    mn = int(check.get("min", 1))
    return n >= mn, f"rows_count={n} (min {mn})"


def _chk_lineage_min(check: dict, h: dict) -> tuple[bool | None, str]:
    n = h.get("lineage_captures")
    if not isinstance(n, int) or isinstance(n, bool):
        return None, "health.lineage_captures 缺失，判不了"
    mn = int(check.get("min", 1))
    return n >= mn, f"lineage_captures={n} (min {mn})"


def _chk_failed_checks_max(check: dict, h: dict) -> tuple[bool | None, str]:
    q = h.get("quality")
    if not isinstance(q, dict) or not isinstance(q.get("failed"), list):
        return None, "health.quality.failed 缺失，判不了"
    mx = int(check.get("max", 0))
    n = len(q["failed"])
    return n <= mx, f"failed_checks={n} (max {mx})"


def _chk_coverage_has_floor(check: dict, h: dict) -> tuple[bool | None, str]:
    cov = h.get("coverage")
    if not isinstance(cov, dict):
        return None, "health.coverage 缺失，判不了"
    mn = cov.get("min")
    return mn not in (None, ""), f"coverage.min={mn!r}"


def _chk_versions_min(check: dict, h: dict) -> tuple[bool | None, str]:
    n = h.get("versions_total")
    if not isinstance(n, int) or isinstance(n, bool):
        return None, "health.versions_total 缺失，判不了"
    mn = int(check.get("min", 1))
    return n >= mn, f"versions_total={n} (min {mn})"


_CHECKS = {
    "state_ok": _chk_state_ok,
    "quality_ok": _chk_quality_ok,
    "freshness_fresh": _chk_freshness_fresh,
    "rows_min": _chk_rows_min,
    "lineage_min": _chk_lineage_min,
    "failed_checks_max": _chk_failed_checks_max,
    "coverage_has_floor": _chk_coverage_has_floor,
    "versions_min": _chk_versions_min,
}

_SNAPSHOT_KEYS = (
    "state", "version", "rows_count", "watermark", "coverage", "freshness",
    "quality", "versions_total", "lineage_captures", "as_of", "built_at",
)


def _run_check(check: dict, health: dict) -> tuple[bool | None, str]:
    fn = _CHECKS.get(str(check.get("kind")))
    if fn is None:
        return None, f"未知判据类型 check.kind={check.get('kind')!r}（fail-closed，不通过）"
    return fn(check, health)


# ── 判定 ─────────────────────────────────────────────────────────────────────


def evaluate_dataset(
    health: dict,
    ruler: Ruler,
    *,
    gate: str = "all-pass",
    as_of: str | None = None,
) -> dict:
    """一个 dataset 的健康行 × 一把尺子 → 一条 verdict（纯函数）。"""
    if gate not in GATES:
        raise ValueError(f"gate {gate!r} 不在数据线闭集 {GATES}")
    dataset_id = health.get("dataset_id")
    if not isinstance(dataset_id, str) or not dataset_id:
        raise ValueError("health 缺少 dataset_id，无法判定")

    criteria: list[dict] = []
    for c in ruler.criteria:
        ok, detail = _run_check(c["check"], health)
        criteria.append({"id": c["id"], "title": c["title"], "ok": ok, "detail": detail})

    if any(r["ok"] is False for r in criteria):
        outcome = "fail"
    elif any(r["ok"] is None for r in criteria):
        outcome = "inconclusive"
    else:
        outcome = "pass"

    return {
        "schema": VERDICT_SCHEMA,
        "subject_kind": "dataset",
        "subject_key": dataset_id,
        "subject_version": str(health.get("version") or "none"),
        "ruler_kind": "rubric",
        "ruler_key": ruler.key,
        "ruler_digest": ruler.digest,
        "gate": gate,
        "outcome": outcome,
        "as_of": as_of or utc_now_iso(),
        "evidence": {
            "criteria": criteria,
            "snapshot": {k: health.get(k) for k in _SNAPSHOT_KEYS if k in health},
        },
    }


# ── 本地追加账本 ─────────────────────────────────────────────────────────────


class VerdictLedger:
    """Append-only JSONL. 显式 path > `FD_VERDICT_LEDGER` > `<root>/verdicts.jsonl`。"""

    def __init__(self, root: str | os.PathLike | None = None, path: str | os.PathLike | None = None):
        if path is not None:
            self.path = Path(path).expanduser()
        elif os.environ.get(ENV_LEDGER, "").strip():
            self.path = Path(os.environ[ENV_LEDGER]).expanduser()
        else:
            base = Path(root).expanduser() if root is not None else layers_root()
            self.path = base / "verdicts.jsonl"

    def append(self, verdict: dict) -> None:
        line = json.dumps(verdict, ensure_ascii=False, sort_keys=True) + "\n"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _LEDGER_LOCK:
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(line)

    def list(self, dataset_id: str | None = None, limit: int | None = None) -> list[dict]:
        if not self.path.exists():
            return []
        out: list[dict] = []
        with self.path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue  # 半行（崩溃/并发写）不拖垮读
                if not isinstance(rec, dict):
                    continue
                if dataset_id is not None and rec.get("subject_key") != dataset_id:
                    continue
                out.append(rec)
        if limit is not None and limit >= 0:
            out = out[-limit:]
        return out

    def latest(self, dataset_id: str) -> dict | None:
        recs = self.list(dataset_id)
        return recs[-1] if recs else None


# ── trust 块（QueryEnvelope.trust / dataset_health.verdict）──────────────────


def _criteria_rollup(verdict: dict) -> dict:
    crit = ((verdict.get("evidence") or {}).get("criteria")) or []
    return {
        "passed": sum(1 for c in crit if c.get("ok") is True),
        "failed": [c.get("id") for c in crit if c.get("ok") is False],
        "inconclusive": [c.get("id") for c in crit if c.get("ok") is None],
        "total": len(crit),
    }


def trust_block(
    dataset_id: str,
    version: str | None,
    ledger: VerdictLedger | None = None,
) -> dict:
    """QueryEnvelope.trust：取数时自己就能判这份数据可不可信。

    verdict ∈ pass | fail | inconclusive | stale | unverified
    - stale：最近判定针对的 subject_version ≠ 当前版本（旧判定，不当新信任用）；
    - unverified：还没有该 dataset 的 verdict（不假装可信）。
    """
    ledger = ledger or VerdictLedger()
    v = ledger.latest(dataset_id)
    if v is None:
        return {
            "verdict": "unverified",
            "evaluated_version": None,
            "ruler_key": None,
            "ruler_digest": None,
            "gate": None,
            "as_of": None,
            "criteria": None,
            "note": "该 dataset 还没有 bench 判定（verdict）；跑 bench.verdict.emit_dataset_verdicts 生成",
        }
    matched = version is not None and v.get("subject_version") == version
    return {
        "verdict": v.get("outcome") if matched else "stale",
        "outcome": v.get("outcome"),
        "evaluated_version": v.get("subject_version"),
        "ruler_key": v.get("ruler_key"),
        "ruler_digest": v.get("ruler_digest"),
        "gate": v.get("gate"),
        "as_of": v.get("as_of"),
        "criteria": _criteria_rollup(v),
    }


def verdict_summary(
    dataset_id: str,
    version: str | None,
    ledger: VerdictLedger | None = None,
) -> dict | None:
    """dataset_health 的 verdict 摘要（没有判定 → None）。"""
    ledger = ledger or VerdictLedger()
    v = ledger.latest(dataset_id)
    if v is None:
        return None
    return {
        "outcome": v.get("outcome"),
        "matches_current_version": bool(version is not None and v.get("subject_version") == version),
        "evaluated_version": v.get("subject_version"),
        "ruler_key": v.get("ruler_key"),
        "ruler_digest": v.get("ruler_digest"),
        "gate": v.get("gate"),
        "as_of": v.get("as_of"),
        "criteria": _criteria_rollup(v),
    }


# ── 编排：判定 → 落账本 →（可选）上报知验台 ────────────────────────────────────


def record_verdict(
    health: dict,
    *,
    ruler: Ruler | None = None,
    ledger: VerdictLedger | None = None,
    client: BenchMachineClient | None = None,
    report: bool = True,
) -> dict:
    """一格 health → 判定 → 追加本地账本 → 上报（若配置了知验台）。"""
    ruler = ruler or get_ruler()
    verdict = evaluate_dataset(health, ruler)
    ledger = ledger or VerdictLedger()
    ledger.append(verdict)

    delivery: dict
    if not report:
        delivery = {"reported": False, "reason": "report_disabled"}
    else:
        client = client or client_from_env()
        if client is None:
            delivery = {"reported": False, "reason": "bench_not_configured"}
        else:
            delivery = client.report_verdict(verdict)
    from fd_open_data_mcp.metrics import emit_event

    emit_event(
        "bench.verdict",
        dataset_id=verdict.get("dataset_id"),
        version=verdict.get("version"),
        outcome=verdict.get("outcome"),
        ruler_key=verdict.get("ruler_key"),
        reported=bool(delivery.get("reported")),
    )
    return {"verdict": verdict, "delivery": delivery, "ledger_path": str(ledger.path)}


def emit_dataset_verdicts(
    *,
    root: str | os.PathLike | None = None,
    dataset_ids: list[str] | None = None,
    ruler_key: str | None = None,
    report: bool = True,
    ledger: VerdictLedger | None = None,
    client: BenchMachineClient | None = None,
    today: date | None = None,
) -> dict:
    """对所有（或指定）dataset：health → evaluate → ledger →（可选）bench 上报。"""
    from fd_open_data_mcp.layers.health import dataset_ids as list_dataset_ids
    from fd_open_data_mcp.layers.health import health_one
    from fd_open_data_mcp.layers.stores import DatasetStore, RawStore

    ds_store = DatasetStore(root)
    raw_store = RawStore(root)
    ruler = get_ruler(ruler_key)
    ledger = ledger or VerdictLedger(root=root)
    day = today or date.today()

    ids = list(dataset_ids) if dataset_ids else list_dataset_ids(ds_store)
    emitted: list[dict] = []
    reported = 0
    for did in ids:
        health = health_one(ds_store, raw_store, did, day)
        res = record_verdict(health, ruler=ruler, ledger=ledger, client=client, report=report)
        v = res["verdict"]
        if res["delivery"].get("reported"):
            reported += 1
        emitted.append({
            "dataset_id": did,
            "subject_version": v["subject_version"],
            "outcome": v["outcome"],
            "verdict": v,
            "delivery": res["delivery"],
        })

    return {
        "schema": "fd-data-verdict-emit/v1",
        "ruler_key": ruler.key,
        "ruler_digest": ruler.digest,
        "ledger_path": str(ledger.path),
        "emitted": emitted,
        "reported_to_bench": reported,
        "bench_configured": client is not None or client_from_env() is not None,
    }


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(
        description="生成 dataset bench 判定（ruler → verdict → 本地账本；配了知验台再上报）"
    )
    ap.add_argument("--root", default=None, help="layers 存储根（默认 ~/.finddata/layers）")
    ap.add_argument("--dataset", action="append", default=None, help="只判定该 dataset（可多次）")
    ap.add_argument("--ruler", default=None, help="ruler key（默认 dataset.default 或 FD_BENCH_RULER）")
    ap.add_argument("--no-report", action="store_true", help="只落本地账本，不上报知验台")
    args = ap.parse_args(argv)
    out = emit_dataset_verdicts(
        root=args.root, dataset_ids=args.dataset, ruler_key=args.ruler, report=not args.no_report
    )
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
