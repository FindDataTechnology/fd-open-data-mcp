"""斗南鲜花增量 tick：本地回路的单次执行体（可被 DAAS runner / FACET work / launchd 任意调度器接）。

    python -m fd_open_data_mcp.layers.dounan_tick --pages 1

一次 tick：
  L1  抓列表页 -> 找未抓过的文章 URL -> 只抓新文章（RawCapture 入 raw store）
  L2  用 raw store 里每篇文章「最新 capture」重建 dataset -> 质量门 -> latest
  W2  bench 判定：health → ruler → verdict 落本地账本（配了知验台再上报）
  L3  query_concept("price.avg") 出信封（freshness 随水位判定，trust 带 bench 判定摘要）

幂等：重复 tick 不产生新 capture（除非页面出现新文章），version 不变。
状态：<root>/state/dounan-flower-price.json
"""
from __future__ import annotations

import argparse
import json
import sys
import uuid
from datetime import date, datetime, timezone
from pathlib import Path

from .contracts import ConceptBinding, utc_now_iso
from .dounan_pilot import BINDINGS, KIND, _capture_url, _page_url
from .flower import (
    DATASET_ID,
    SOURCE_ID,
    decode_html,
    flower_spec,
    parse_article,
    parse_list_items,
)
from .query import query_concept
from .stores import DEFAULT_ROOT, BindingStore, DatasetStore, RawStore, _atomic_write


def _state_path(root: Path) -> Path:
    return root / "state" / f"{SOURCE_ID}.json"


def tick(
    *,
    pages: int = 1,
    root: str | Path = DEFAULT_ROOT,
    session=None,
    today: date | None = None,
) -> dict:
    root = Path(root).expanduser()
    raw_store = RawStore(root)
    ds_store = DatasetStore(root)
    b_store = BindingStore(root)

    # spec 与绑定幂等落盘（首次 tick 也自足）
    spec = flower_spec()
    ds_store.save_spec(spec)
    for concept, column in BINDINGS:
        b_store.put(ConceptBinding(
            concept=concept, dataset_id=DATASET_ID, column=column, unit=None,
            confidence=1.0, provenance="pilot-hand", reviewed=True,
        ))

    if session is None:
        import requests
        import urllib3

        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        session = requests.Session()

    run = {
        "run_id": f"run_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:6]}",
        "source_id": SOURCE_ID,
        "kind": f"{KIND}_tick",
        "started_at": utc_now_iso(),
        "finished_at": None,
        "status": "running",
        "captures": [],
        "errors": [],
    }

    # ---------------- L1: 列表页 -> 未抓过的文章 URL -> 抓 ----------------
    index_captures = []
    for page_no in range(1, pages + 1):
        cap = _capture_url(session, raw_store, run, _page_url(page_no))
        if cap is not None:
            index_captures.append(cap)

    candidates: list[dict] = []
    seen: set[str] = set()
    for cap in index_captures:
        html = decode_html(raw_store.read_bytes(cap), cap.encoding)
        for item in parse_list_items(html):
            if item["url"] in seen:
                continue
            seen.add(item["url"])
            candidates.append(item)

    known_urls = {c.url for c in raw_store.list_captures(SOURCE_ID)}
    new_article_captures = []
    for item in candidates:
        if item["url"] in known_urls:
            continue
        cap = _capture_url(session, raw_store, run, item["url"])
        if cap is not None:
            new_article_captures.append(cap)

    run["finished_at"] = utc_now_iso()
    if not run["captures"]:
        run["status"] = "failed"
    elif run["errors"]:
        run["status"] = "partial"
    else:
        run["status"] = "success"
    raw_store.save_run(run)

    # ---------------- L2: 每篇文章最新 capture -> 重建 dataset ----------------
    latest_by_url: dict[str, object] = {}
    for cap in raw_store.list_captures(SOURCE_ID):
        if "/c/" not in cap.url:  # 只看文章 capture（列表页不是数据行）
            continue
        cur = latest_by_url.get(cap.url)
        if cur is None or (cap.fetched_at, cap.capture_id) >= (cur.fetched_at, cur.capture_id):
            latest_by_url[cap.url] = cap
    used_caps = sorted(latest_by_url.values(), key=lambda c: (c.fetched_at, c.capture_id))

    rows: list[dict] = []
    for cap in used_caps:
        html = decode_html(raw_store.read_bytes(cap), cap.encoding)
        rows.extend(parse_article(html, {"url": cap.url}))

    version = ds_store.build_and_save(
        spec, rows, capture_ids=[c.capture_id for c in used_caps], built_at=run["finished_at"],
    )

    # ---------------- W2: bench 判定（ruler → verdict → 本地账本 / 知验台） ----------------
    from ..bench.verdict import VerdictLedger, record_verdict
    from .health import health_one

    health = health_one(ds_store, raw_store, DATASET_ID, today or date.today())
    vr = record_verdict(health, ledger=VerdictLedger(root=root))
    verdict = vr["verdict"]

    # ---------------- L3: 查询信封 ----------------
    envelope = query_concept(
        "price.avg", dataset_store=ds_store, binding_store=b_store, raw_store=raw_store, today=today,
    )

    summary = {
        "status": run["status"],
        "run_id": run["run_id"],
        "L1": {
            "index_captures": len(index_captures),
            "candidates": len(candidates),
            "new_article_captures": len(new_article_captures),
            "errors": run["errors"],
        },
        "L2": {
            "dataset_id": DATASET_ID,
            "version": version.version,
            "rows_count": version.rows_count,
            "watermark": version.watermark,
            "coverage": version.coverage,
            "quality_ok": version.quality["ok"],
            "failed_checks": [c["id"] for c in version.quality["checks"] if not c["ok"]],
            "lineage_captures": len(used_caps),
        },
        "L3": {
            "as_of": envelope["as_of"],
            "watermark": envelope["watermark"],
            "freshness": envelope["freshness"],
            "trust": envelope.get("trust"),
            "rows_total": len(envelope["rows"]),
        },
        "verdict": {
            "outcome": verdict["outcome"],
            "ruler_key": verdict["ruler_key"],
            "ruler_digest": verdict["ruler_digest"],
            "delivery": vr["delivery"],
            "ledger_path": vr["ledger_path"],
        },
    }

    state = {
        "source_id": SOURCE_ID,
        "last_tick_at": run["finished_at"],
        "status": run["status"],
        "run_id": run["run_id"],
        "new_article_captures": len(new_article_captures),
        "dataset_id": DATASET_ID,
        "dataset_version": version.version,
        "rows_count": version.rows_count,
        "watermark": version.watermark,
        "quality_ok": version.quality["ok"],
        "freshness": envelope["freshness"],
        "verdict_outcome": verdict["outcome"],
        "verdict_ruler": verdict["ruler_key"],
    }
    state_path = _state_path(root)
    _atomic_write(state_path, json.dumps(state, ensure_ascii=False, indent=2).encode("utf-8"))
    summary["state_path"] = str(state_path)
    return summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="斗南鲜花增量 tick（L1 抓新文章 -> L2 重建 dataset -> L3 信封）")
    ap.add_argument("--pages", type=int, default=1, help="列表页页数")
    ap.add_argument("--root", default=DEFAULT_ROOT, help="layers 存储根（默认 ~/.finddata/layers）")
    args = ap.parse_args(argv)
    summary = tick(pages=args.pages, root=args.root)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["status"] == "success" else 1


if __name__ == "__main__":
    sys.exit(main())