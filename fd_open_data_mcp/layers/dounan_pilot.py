"""斗南鲜花试点编排：L1 取数 -> L2 数据集 -> L3 绑定/查询信封。

    python -m fd_open_data_mcp.layers.dounan_pilot --pages 2 --articles 6

三步各管各的：
  L1  fetch_to_capture() 只抓字节 + 记 RawCapture（不知道列/单位/概念）
  L2  build_quotes_dataset() 只读 RawCapture 的字节 -> 解析 -> 质量门 -> DatasetVersion
  L3  bind_and_query() 只写 ConceptBinding + query_concept 出 QueryEnvelope
"""
from __future__ import annotations

import argparse
import json
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .contracts import ConceptBinding, RawCapture, make_capture, utc_now_iso
from .flower import (
    DATASET_ID,
    LIST_BASE,
    SOURCE_ID,
    USER_AGENT,
    decode_html,
    flower_spec,
    parse_article,
    parse_list_items,
)
from .query import query_concept
from .stores import DEFAULT_ROOT, BindingStore, DatasetStore, RawStore

KIND = "pilot_dounan"
BINDINGS = (
    ("price.high", "price_high"),
    ("price.low", "price_low"),
    ("price.avg", "price_avg"),
)


def _page_url(page_no: int) -> str:
    if page_no <= 1:
        return LIST_BASE + "index.shtml"
    return LIST_BASE + f"index_{page_no}.shtml"


def _fetch(session, url: str) -> dict:
    """L1 取数原语：返回 {url, http_status, content_type, raw, encoding, error}。失败不抛。"""
    try:
        resp = session.get(url, headers={"User-Agent": USER_AGENT}, timeout=30, verify=False)
    except Exception as e:  # noqa: BLE001 — 单独一次失败只记账，不断整轮
        return {"url": url, "http_status": 0, "content_type": None, "raw": b"", "encoding": None,
                "error": f"{type(e).__name__}: {str(e)[:160]}"}
    encoding = None
    if resp.encoding and resp.encoding.lower() not in ("iso-8859-1", "latin-1"):
        encoding = resp.encoding
    return {
        "url": url,
        "http_status": int(resp.status_code),
        "content_type": resp.headers.get("Content-Type"),
        "raw": resp.content or b"",
        "encoding": encoding,
        "error": None,
    }


def _capture_url(session, raw_store: RawStore, run: dict, url: str) -> RawCapture | None:
    """一次 URL 取数 → RawCapture（落 raw store）→ 记账到 run。"""
    fetched_at = utc_now_iso()
    r = _fetch(session, url)
    if r["error"] or r["http_status"] != 200 or not r["raw"]:
        run["errors"].append({"url": url, "http_status": r["http_status"],
                              "error": r["error"] or "non-200 or empty body"})
        return None
    cap = make_capture(
        source_id=SOURCE_ID,
        run_id=run["run_id"],
        url=url,
        fetched_at=fetched_at,
        http_status=r["http_status"],
        content_type=r["content_type"],
        raw=r["raw"],
        encoding=r["encoding"],
    )
    raw_store.put_bytes(r["raw"])
    raw_store.put_capture(cap)
    run["captures"].append(cap.capture_id)
    return cap


def run_pilot(
    *,
    pages: int = 2,
    articles: int = 6,
    root: str | Path = DEFAULT_ROOT,
    session=None,
    out: str | Path | None = None,
) -> dict:
    root = Path(root).expanduser()
    raw_store = RawStore(root)
    ds_store = DatasetStore(root)
    b_store = BindingStore(root)

    if session is None:
        import requests
        import urllib3

        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        session = requests.Session()

    run = {
        "run_id": f"run_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:6]}",
        "source_id": SOURCE_ID,
        "kind": KIND,
        "started_at": utc_now_iso(),
        "finished_at": None,
        "status": "running",
        "captures": [],
        "errors": [],
    }

    # ---------------- L1: 取数（只落字节 + RawCapture） ----------------
    index_captures: list[RawCapture] = []
    for page_no in range(1, pages + 1):
        cap = _capture_url(session, raw_store, run, _page_url(page_no))
        if cap is not None:
            index_captures.append(cap)

    # 列表页 -> 文章 URL（爬取范围决策属于 L1 编排；这里只取 URL 元数据）
    seen_urls: set[str] = set()
    picked: list[dict] = []
    for cap in index_captures:
        html = decode_html(raw_store.read_bytes(cap), cap.encoding)
        for item in parse_list_items(html):
            if item["url"] in seen_urls:
                continue
            seen_urls.add(item["url"])
            picked.append(item)
    picked = picked[:articles]

    article_captures: list[RawCapture] = []
    for meta in picked:
        cap = _capture_url(session, raw_store, run, meta["url"])
        if cap is not None:
            article_captures.append(cap)

    run["finished_at"] = utc_now_iso()
    if not run["captures"]:
        run["status"] = "failed"
    elif run["errors"]:
        run["status"] = "partial"
    else:
        run["status"] = "success"
    raw_store.save_run(run)

    # ---------------- L2: 只读 raw 字节 -> 解析 -> 质量门 ----------------
    spec = flower_spec()
    spec_hash = ds_store.save_spec(spec)
    rows: list[dict] = []
    parsed_captures: list[str] = []
    for cap in article_captures:
        # L2 只读 raw 字节：url 从 capture 元数据取，title/publish_date 从正文页自身抽
        html = decode_html(raw_store.read_bytes(cap), cap.encoding)
        rows.extend(parse_article(html, {"url": cap.url}))
        parsed_captures.append(cap.capture_id)
    version = ds_store.build_and_save(
        spec, rows, capture_ids=parsed_captures, built_at=run["finished_at"],
    )

    # ---------------- L3: 绑定 + 查询信封 ----------------
    for concept, column in BINDINGS:
        b_store.put(ConceptBinding(
            concept=concept, dataset_id=DATASET_ID, column=column, unit=None,
            confidence=1.0, provenance="pilot-hand", reviewed=True,
        ))
    envelope = query_concept(
        "price.avg", dataset_store=ds_store, binding_store=b_store, raw_store=raw_store,
    )

    summary = {
        "run": {"run_id": run["run_id"], "status": run["status"],
                "started_at": run["started_at"], "finished_at": run["finished_at"],
                "captures_total": len(run["captures"]), "errors": run["errors"]},
        "L1": {
            "index_captures": [c.capture_id for c in index_captures],
            "article_captures": [c.capture_id for c in article_captures],
            "captures": [
                {"capture_id": c.capture_id, "url": c.url, "http_status": c.http_status,
                 "bytes_size": c.bytes_size, "content_hash": c.content_hash[:16]}
                for c in [*index_captures, *article_captures]
            ],
        },
        "L2": {
            "dataset_id": DATASET_ID,
            "spec_hash": spec_hash,
            "version": version.version,
            "rows_count": version.rows_count,
            "watermark": version.watermark,
            "coverage": version.coverage,
            "quality": version.quality,
            "lineage_captures": len(parsed_captures),
        },
        "L3": {
            "envelope_head": {k: v for k, v in envelope.items() if k != "rows"},
            "rows_total": len(envelope["rows"]),
            "rows_preview": envelope["rows"][-3:],
        },
    }

    out_path = Path(out).expanduser() if out else (root / "pilot_dounan_summary.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    summary["summary_path"] = str(out_path)
    return summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="斗南鲜花数据分层试点（L1 -> L2 -> L3）")
    ap.add_argument("--pages", type=int, default=2, help="列表页页数（第1页 index.shtml，第2页起 index_<n>.shtml）")
    ap.add_argument("--articles", type=int, default=6, help="取样文章篇数（最新在前）")
    ap.add_argument("--root", default=DEFAULT_ROOT, help="layers 存储根（默认 ~/.finddata/layers）")
    ap.add_argument("--out", default=None, help="试点摘要输出 json 路径")
    args = ap.parse_args(argv)
    summary = run_pilot(pages=args.pages, articles=args.articles, root=args.root, out=args.out)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["run"]["status"] == "success" else 1


if __name__ == "__main__":
    sys.exit(main())