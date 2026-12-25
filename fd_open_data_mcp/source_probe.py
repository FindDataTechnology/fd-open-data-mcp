"""源侦查（source_probe）：给一个 URL，在提交任务前先看清「前面是什么」。

自助爬虫的入口不是让用户/智能体凭空写抽取规则，而是先 probe 一次：

1. 过安全闸（``check_target``：字面 IP / DNS 解析；重定向逐跳 ``check_redirect``；
   robots.txt ``robots_allows``）。被拒 → 零内容返回（``ok=False`` 带 stage/reason）。
2. 抓一页 HTML，抽**结构证据**：``title``、表格（列头 + 样例行）、重复元素字段候选
   （带 id/class 的元素，按出现次数排）。
3. 给一份 ``suggested_extraction_spec``——能满足 ``validate_extraction_spec`` 的
   初始字段（top 元素候选 + title）；页面没有可区分结构时给空数组并明说
   ``needs_fields``，不硬凑一个抽不到东西的规则。

每次调用（含被拒）往 ``<layers_root>/source_probes.jsonl`` 追一行台账——
「这个源被看过 / 被拒过」本身就是要留痕的事实。``FD_SOURCE_PROBE_LEDGER`` 可覆盖路径。
"""
from __future__ import annotations

import html.parser
import json
import os
import re
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

from fd_open_data_mcp.target_safety import (
    check_redirect,
    check_target,
    robots_allows,
)

PROBE_SCHEMA = "source-probe/v1"
PROBE_LEDGER_ENV = "FD_SOURCE_PROBE_LEDGER"
_LAYERS_ROOT_ENV = "FD_LAYERS_ROOT"
_CANDIDATE_TAGS = frozenset({
    "td", "th", "span", "div", "p", "a", "li", "dt", "dd", "strong",
    "em", "b", "h1", "h2", "h3", "h4", "time", "label", "small", "code",
})
_MAX_REDIRECTS = 5
_MAX_TEXT_SAMPLE = 80


def probe_ledger_path(path=None) -> Path:
    if path is not None:
        return Path(path).expanduser()
    env = (os.environ.get(PROBE_LEDGER_ENV) or "").strip()
    if env:
        return Path(env).expanduser()
    layers = Path(os.environ.get(_LAYERS_ROOT_ENV) or "~/.finddata/layers").expanduser()
    return layers / "source_probes.jsonl"


def append_probe_record(record: dict, *, path=None) -> Path:
    target = probe_ledger_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True, default=str) + "\n")
    return target


# ── HTML 结构分析（纯函数）───────────────────────────────────────────────────
class _StructureParser(html.parser.HTMLParser):
    """一遍扫完：title、表格（行→单元格文本）、带 id/class 的元素文本候选。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title_parts: list[str] = []
        self._in_title = False
        self.tables: list[dict] = []
        self._table_stack: list[dict] = []
        self.elements: list[dict] = []
        self._open: list[dict] = []

    # -- title --
    def handle_starttag(self, tag, attrs):
        attr = {k: (v or "") for k, v in attrs}
        if tag == "title":
            self._in_title = True
        if tag == "table":
            self._table_stack.append({"rows": [], "row": None, "cell": None})
        elif tag == "tr" and self._table_stack:
            self._table_stack[-1]["row"] = []
        elif tag in ("td", "th") and self._table_stack and self._table_stack[-1]["row"] is not None:
            self._table_stack[-1]["cell"] = []
        el = {"tag": tag, "id": attr.get("id", ""), "classes": tuple(
            c for c in attr.get("class", "").split() if c), "text": [], "depth": len(self._open)}
        self.elements.append(el)
        self._open.append(el)

    def handle_data(self, data):
        if self._in_title:
            self.title_parts.append(data)
        for el in self._open:
            el["text"].append(data)
        if self._table_stack:
            cell = self._table_stack[-1]["cell"]
            if cell is not None:
                cell.append(data)

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        if tag in ("td", "th") and self._table_stack:
            table = self._table_stack[-1]
            if table["cell"] is not None:
                table["row"].append(_clean(" ".join(table["cell"])))
                table["cell"] = None
        elif tag == "tr" and self._table_stack:
            table = self._table_stack[-1]
            if table["row"] is not None:
                if any(c for c in table["row"]):
                    table["rows"].append(table["row"])
                table["row"] = None
        elif tag == "table" and self._table_stack:
            self.tables.append(self._table_stack.pop())
        # 弹栈：从栈顶往下找最近的同名元素（容忍未闭合标签）
        for i in range(len(self._open) - 1, -1, -1):
            if self._open[i]["tag"] == tag:
                del self._open[i:]
                break

    def handle_startendtag(self, tag, attrs):  # <br/> 等自闭合
        return


def _clean(text: str) -> str:
    return " ".join((text or "").split())


def _slug(name: str, fallback: str) -> str:
    slug = re.sub(r"[^0-9a-zA-Z_]+", "_", (name or "").strip().lower()).strip("_")
    if not slug:
        return fallback
    if slug[0].isdigit():
        slug = f"f_{slug}"
    return slug[:40]


def _selector_for(el: dict) -> str | None:
    if el.get("id"):
        return f"{el['tag']}#{el['id']}"
    if el.get("classes"):
        return el["tag"] + "." + ".".join(sorted(el["classes"]))
    return None


def analyze_html(html: str, *, max_tables: int = 5, max_candidates: int = 12) -> dict:
    """从 HTML 里抽结构证据 + 初始字段建议（纯函数，不联网）。"""
    parser = _StructureParser()
    try:
        parser.feed(html or "")
        parser.close()
    except Exception:  # noqa: BLE001 — 坏 HTML 不该让 probe 炸掉
        pass

    title = _clean(" ".join(parser.title_parts)) or None

    tables = []
    for i, table in enumerate(parser.tables[:max_tables]):
        rows = table["rows"]
        cols = max((len(r) for r in rows), default=0)
        tables.append({
            "index": i,
            "rows": len(rows),
            "cols": cols,
            "headers": rows[0][:12] if rows else [],
            "sample_rows": rows[1:4],
        })

    grouped: dict[str, dict] = {}
    for el in parser.elements:
        if el["tag"] not in _CANDIDATE_TAGS:
            continue
        selector = _selector_for(el)
        if selector is None:
            continue
        text = _clean(" ".join(el["text"]))
        if not text or len(text) > 240:
            continue  # 空元素、或包住整页文字的容器不是字段
        bucket = grouped.setdefault(selector, {"selector": selector, "tag": el["tag"], "count": 0,
                                               "sample": text[:_MAX_TEXT_SAMPLE]})
        bucket["count"] += 1
    candidates = sorted(
        (b for b in grouped.values() if b["count"] >= 2),
        key=lambda b: (-b["count"], b["selector"]),
    )[:max_candidates]

    suggested: list[dict] = []
    used_names: set[str] = set()
    if title:
        suggested.append({"name": "title", "selector": "title"})
        used_names.add("title")
    for cand in candidates[:4]:
        raw = cand["selector"].split(".")[-1].split("#")[-1]
        name = _slug(raw or cand["tag"], f"field_{len(suggested) + 1}")
        base, n = name, 2
        while name in used_names:
            name = f"{base}_{n}"
            n += 1
        used_names.add(name)
        suggested.append({"name": name, "selector": cand["selector"]})
        if len(suggested) >= 5:
            break

    return {
        "title": title,
        "tables": tables,
        "field_candidates": candidates,
        "suggested_extraction_spec": suggested,
    }


# ── 抓取（安全闸 + robots + 逐跳重定向复核）──────────────────────────────────
def _fetch_html(url: str, *, client=None, respect_robots: bool = True,
                resolver=None, max_redirects: int = _MAX_REDIRECTS) -> dict:
    import httpx

    verdict = check_target(url, resolver=resolver)
    if not verdict["ok"]:
        return {"ok": False, "stage": "safety", "reason": verdict["reason"],
                "requests_sent": 0, "final_url": url, "resolved_ips": verdict.get("resolved_ips", [])}

    own_client = client is None
    if own_client:
        client = httpx.Client(follow_redirects=False, timeout=20.0)
    robots_allowed = None
    try:
        parsed = urllib.parse.urlparse(url)
        if respect_robots:
            try:
                rb = client.get(f"{parsed.scheme}://{parsed.netloc}/robots.txt")
                if rb.status_code == 200:
                    robots_allowed = robots_allows(parsed.path or "/", rb.text)
                    if not robots_allowed:
                        return {"ok": False, "stage": "robots", "reason": "robots",
                                "requests_sent": 1, "final_url": url,
                                "resolved_ips": verdict.get("resolved_ips", [])}
            except Exception:  # noqa: BLE001 — robots 拿不到按放行（与 fetch_and_extract 一致）
                pass
        current = url
        for _ in range(max_redirects + 1):
            resp = client.get(current)
            if resp.is_redirect:
                nxt = urllib.parse.urljoin(current, resp.headers["location"])
                rv = check_redirect(current, nxt, resolver=resolver)
                if not rv["ok"]:
                    return {"ok": False, "stage": "redirect", "reason": rv["reason"],
                            "requests_sent": 1, "final_url": nxt,
                            "resolved_ips": verdict.get("resolved_ips", [])}
                current = nxt
                continue
            return {"ok": True, "stage": "ok", "status_code": resp.status_code,
                    "content_type": resp.headers.get("content-type", ""),
                    "text": resp.text, "final_url": current, "requests_sent": 1,
                    "robots_allowed": robots_allowed,
                    "resolved_ips": verdict.get("resolved_ips", [])}
        return {"ok": False, "stage": "redirect", "reason": "too_many_redirects",
                "requests_sent": 1, "final_url": current,
                "resolved_ips": verdict.get("resolved_ips", [])}
    except Exception as exc:  # noqa: BLE001 — 传输失败落 stage=fetch
        return {"ok": False, "stage": "fetch", "reason": f"fetch_failed: {exc}",
                "requests_sent": 1, "final_url": url,
                "resolved_ips": verdict.get("resolved_ips", [])}
    finally:
        if own_client:
            client.close()


def probe_source(url: str, *, client=None, respect_robots: bool = True,
                 resolver=None, record: bool = True, ledger_path=None,
                 owner: dict | None = None) -> dict:
    """探一个源：安全闸 → 抓一页 → 结构证据 + 初始字段建议；写 probe 台账。"""
    if not isinstance(url, str) or not url.strip():
        result = {"schema": PROBE_SCHEMA, "ok": False, "stage": "input",
                  "reason": "no_url", "url": url, "requests_sent": 0}
    else:
        url = url.strip()
        fetched = _fetch_html(url, client=client, respect_robots=respect_robots,
                              resolver=resolver)
        if not fetched["ok"]:
            result = {
                "schema": PROBE_SCHEMA, "ok": False, "stage": fetched["stage"],
                "reason": fetched["reason"], "url": url,
                "final_url": fetched.get("final_url"),
                "requests_sent": fetched.get("requests_sent", 0),
            }
        else:
            analysis = analyze_html(fetched["text"])
            result = {
                "schema": PROBE_SCHEMA, "ok": True, "stage": "ok",
                "url": url, "final_url": fetched["final_url"],
                "status_code": fetched["status_code"],
                "content_type": fetched["content_type"],
                "bytes": len(fetched["text"].encode("utf-8", "ignore")),
                "robots_allowed": fetched.get("robots_allowed"),
                "resolved_ips": fetched.get("resolved_ips", []),
                "requests_sent": fetched.get("requests_sent", 1),
                **analysis,
            }
            result["needs_fields"] = not result["suggested_extraction_spec"]

    if record:
        line = {k: v for k, v in result.items() if k not in ("tables", "field_candidates")}
        line["ts"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if owner:
            line["owner_kind"] = owner.get("owner_kind")
            line["owner_id"] = owner.get("owner_id")
        try:
            append_probe_record(line, path=ledger_path)
        except OSError:
            pass  # 台账写不进去不拦 probe 本身
    return result