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

from fd_open_data_mcp.json_source import (
    JSON_MISSING,
    analyze_json_payload,
    try_parse_json_text,
)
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
_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
})
_GENERIC_CLASSES = frozenset({
    "container", "wrapper", "row", "col", "cols", "grid", "flex", "block",
    "inner", "content", "main", "page", "section", "box", "wrap", "clearfix",
    "active", "hidden",
})
_CONTAINER_TAGS = frozenset({"div", "li", "article", "section", "figure"})
_FIELD_TAGS = ("h1", "h2", "h3", "h4", "h5", "h6", "a", "span", "p", "strong",
               "em", "time", "small", "code", "img")
_CARD_FIELD_TAGS = frozenset(_FIELD_TAGS) | frozenset({
    "b", "i", "label", "dt", "dd", "li", "figcaption", "blockquote",
})
_HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_EXCLUDE_ANCESTOR_TAGS = frozenset({"nav", "header", "footer", "aside", "script",
                                    "style", "select", "svg", "noscript"})
_LINK_TEXTS = frozenset({"详情", "更多", "查看", "了解详情", "详情 >", "more", "detail", "read more"})
_IMG_SRC_ATTRS = ("data-src", "data-original", "data-lazy-src", "data-url",
                  "srcset", "data-srcset", "src")
_URL_VALUE_ATTRS = frozenset({
    "href", "src", "action", "poster", "data-src", "data-original",
    "data-lazy-src", "data-url", "srcset", "data-srcset",
})


def _first_srcset_value(value: str) -> str:
    first = (value or "").split(",", 1)[0].strip()
    return first.split()[0] if first else ""


def _image_src_candidate(attrs: dict) -> tuple[str, str] | None:
    """从 <img> 的属性里取真实图片地址（兼容懒加载与 srcset）。"""
    for attr in _IMG_SRC_ATTRS:
        raw = (attrs.get(attr) or "").strip()
        if not raw:
            continue
        if attr in ("srcset", "data-srcset"):
            raw = _first_srcset_value(raw)
        if not raw or raw.lower().startswith("data:"):
            continue
        return raw, attr
    return None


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


def _parse_span_attr(raw) -> int:
    try:
        n = int(str(raw).strip())
    except (TypeError, ValueError):
        return 1
    if n < 1:
        return 1
    return min(n, 50)


def _expand_table_row(table: dict, raw_cells: list[dict]) -> tuple[list[str], list[str]]:
    """展开 rowspan/colspan：跨列复制文本、跨行用占位队列补齐后续行。"""
    if not raw_cells:
        return [], []
    pending = table.setdefault("pending", {})
    texts: list[str] = []
    tags: list[str] = []
    col = 0

    def _fill_pending(c: int) -> int:
        while c in pending:
            entry = pending[c]
            texts.append(entry.get("text") or "")
            tags.append(entry.get("tag") or "td")
            entry["left"] = int(entry.get("left") or 0) - 1
            if entry["left"] <= 0:
                del pending[c]
            c += 1
        return c

    for cell in raw_cells:
        col = _fill_pending(col)
        colspan = max(1, int(cell.get("colspan") or 1))
        rowspan = max(1, int(cell.get("rowspan") or 1))
        text = cell.get("text") or ""
        tag = cell.get("tag") or "td"
        for j in range(colspan):
            idx = col + j
            texts.append(text)
            tags.append(tag)
            if rowspan > 1:
                pending[idx] = {"text": text, "tag": tag, "left": rowspan - 1}
        col += colspan
    col = _fill_pending(col)
    for c in sorted(k for k in list(pending) if k >= col):
        while len(texts) < c:
            texts.append("")
            tags.append("td")
        if c not in pending:
            continue
        entry = pending[c]
        texts.append(entry.get("text") or "")
        tags.append(entry.get("tag") or "td")
        entry["left"] = int(entry.get("left") or 0) - 1
        if entry["left"] <= 0:
            del pending[c]
    return texts, tags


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

    def _add_element(self, tag, attr, *, push: bool):
        parent = self._open[-1] if self._open else None
        el = {"tag": tag, "id": attr.get("id", ""), "classes": tuple(
            c for c in attr.get("class", "").split() if c), "text": [],
            "depth": len(self._open), "attrs": attr,
            "parent": parent, "children": []}
        if parent is not None:
            parent["children"].append(el)
        self.elements.append(el)
        if push and tag not in _VOID_TAGS:
            self._open.append(el)
        return el

    # -- title --
    def handle_starttag(self, tag, attrs):
        attr = {k: (v or "") for k, v in attrs}
        if tag == "title":
            self._in_title = True
        el = self._add_element(tag, attr, push=True)
        if tag == "table":
            self._table_stack.append({
                "rows": [], "row": None, "row_tags": [], "row_cells": [],
                "rows_tr_idx": [], "rows_raw_tags": [], "tr_index": 0,
                "pending": {}, "cell": None, "cell_tag": None, "el": el,
                "thead_depth": 0, "row_in_thead": False,
                "rows_in_thead": []})
        elif tag == "thead" and self._table_stack:
            self._table_stack[-1]["thead_depth"] = (
                self._table_stack[-1].get("thead_depth", 0) + 1)
        elif tag == "tr" and self._table_stack:
            table = self._table_stack[-1]
            table["row"] = []
            table["row_tags"] = []
            table["row_cells"] = []
            table["tr_index"] = table.get("tr_index", 0) + 1
            table["row_tr_idx"] = table["tr_index"]
            table["row_in_thead"] = (
                table.get("thead_depth", 0) > 0)
        elif tag in ("td", "th") and self._table_stack and self._table_stack[-1]["row"] is not None:
            table = self._table_stack[-1]
            table["cell"] = []
            table["cell_tag"] = tag
            table["cell_meta"] = {
                "tag": tag,
                "colspan": _parse_span_attr(attr.get("colspan")),
                "rowspan": _parse_span_attr(attr.get("rowspan")),
            }

    def handle_startendtag(self, tag, attrs):
        attr = {k: (v or "") for k, v in attrs}
        self._add_element(tag, attr, push=False)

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
        if tag in _VOID_TAGS:
            return
        if tag in ("td", "th") and self._table_stack:
            table = self._table_stack[-1]
            if table["cell"] is not None:
                meta = table.get("cell_meta") or {}
                table["row"].append(_clean(" ".join(table["cell"])))
                table["row_tags"].append(table["cell_tag"] or tag)
                table.setdefault("row_cells", []).append({
                    "text": _clean(" ".join(table["cell"])),
                    "tag": table["cell_tag"] or tag,
                    "colspan": meta.get("colspan", 1),
                    "rowspan": meta.get("rowspan", 1),
                })
                table["cell"] = None
                table["cell_tag"] = None
                table["cell_meta"] = None
        elif tag == "tr" and self._table_stack:
            table = self._table_stack[-1]
            if table["row"] is not None:
                raw_cells = table.get("row_cells") or []
                texts, tags = _expand_table_row(table, raw_cells)
                if any(c for c in texts):
                    table["rows"].append(texts)
                    # row_tags / rows_in_thead 与 rows 对齐：只保留有内容的行
                    table.setdefault("rows_tags", []).append(tags)
                    table.setdefault("rows_in_thead", []).append(
                        bool(table.get("row_in_thead")))
                    table.setdefault("rows_tr_idx", []).append(
                        table.get("row_tr_idx") or table.get("tr_index", 1))
                    table.setdefault("rows_raw_tags", []).append(
                        [c.get("tag") or "td" for c in raw_cells])
                table["row"] = None
                table["row_tags"] = []
                table["row_cells"] = []
                table["row_in_thead"] = False
        elif tag == "thead" and self._table_stack:
            table = self._table_stack[-1]
            table["thead_depth"] = max(0, table.get("thead_depth", 0) - 1)
        elif tag == "table" and self._table_stack:
            self.tables.append(self._table_stack.pop())
        # 弹栈：从栈顶往下找最近的同名元素（容忍未闭合标签）
        for i in range(len(self._open) - 1, -1, -1):
            if self._open[i]["tag"] == tag:
                del self._open[i:]
                break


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


def _walk_descendants(el: dict):
    for child in el.get("children", []):
        yield child
        yield from _walk_descendants(child)


def _table_selector(table: dict) -> str:
    el = table["el"]
    sel = _selector_for(el)
    if sel:
        return sel
    parent = el.get("parent")
    siblings = [c for c in (parent["children"] if parent else [el]) if c["tag"] == "table"]
    idx = next((i for i, c in enumerate(siblings, 1) if c is el), 1)
    return f"table:nth-of-type({idx})"


def _unique_name(base: str, used: set[str]) -> str:
    name, n = base, 2
    while name in used:
        name = f"{base}_{n}"
        n += 1
    used.add(name)
    return name


def _table_collection(table: dict, html: str,
                     base_url: str | None = None) -> dict | None:
    from fd_open_data_mcp.user_target import extract_rows

    rows = table["rows"]
    if len(rows) < 2:
        return None
    cols = max((len(r) for r in rows), default=0)
    if cols < 2:
        return None
    tags_rows = table.get("rows_tags") or []
    rows_in_thead = table.get("rows_in_thead") or []
    first_tags = tags_rows[0] if tags_rows else []
    first_in_thead = bool(rows_in_thead and rows_in_thead[0])
    has_th_header = (bool(first_tags) and all(t == "th" for t in first_tags)) or first_in_thead
    data_rows = len(rows) - 1 if has_th_header else len(rows)
    if data_rows < 2:
        return None
    used: set[str] = set()
    if has_th_header:
        names = []
        for i in range(cols):
            raw = _clean(rows[0][i]) if i < len(rows[0]) else ""
            base = _unique_name(raw[:40] if raw else f"col_{i + 1}", used)
            names.append(base)
    else:
        names = [_unique_name(f"col_{i + 1}", used) for i in range(cols)]
    fields = [{"name": name, "col": i} for i, name in enumerate(names)]
    item_selector = f"{_table_selector(table)} tr"
    # 表内链接列（如名称列里的 <a href="/detail/...">）：同一列 ≥2 行有 href 且值
    # 不完全相同就追加一个 <列名>_link 字段，值为按页 URL 绝对化后的地址。
    try:
        probe_fields = [{"name": f"__link_probe_{i}", "col": i, "attr": "href"}
                        for i in range(cols)]
        probe_rows = extract_rows(html, probe_fields,
                                  item_selector=item_selector,
                                  max_rows=1000, base_url=base_url)
        for i in range(cols):
            vals = []
            for row in probe_rows:
                v = row.get(f"__link_probe_{i}")
                if not isinstance(v, str):
                    continue
                v = v.strip()
                if not v or v == "#" or v.lower().startswith("javascript:"):
                    continue
                vals.append(v)
            if len(vals) >= 2 and len(set(vals)) >= 2:
                base = names[i] or f"col_{i + 1}"
                link_name = _unique_name(f"{base}_link" if base != "link" else "link", used)
                fields.append({"name": link_name, "col": i, "attr": "href"})
    except Exception:  # noqa: BLE001 — 链接列探测失败不阻断表格基础字段
        pass
    try:
        all_rows = extract_rows(html, fields, item_selector=item_selector,
                                max_rows=1000, base_url=base_url)
    except Exception:  # noqa: BLE001 — 探测阶段不因单个表结构异常中断
        return None
    if not all_rows:
        return None
    return {
        "mode": "table",
        "item_selector": item_selector,
        "fields": fields,
        "preview_rows": all_rows[:3],
        "row_count": len(all_rows),
    }


def _is_repeated_container(el: dict, parent: dict | None) -> str | None:
    tag = el["tag"]
    if tag not in _CONTAINER_TAGS:
        return None
    classes = tuple(el.get("classes") or ())
    meaningful = [c for c in classes if c.lower() not in _GENERIC_CLASSES]
    if classes and meaningful:
        return tag + "." + ".".join(sorted(classes))
    if classes and not meaningful:
        return None  # 只有布局类名的 div 通常是容器壳，不是一条数据
    if tag == "article":
        return "article"
    if tag == "li" and parent is not None and parent["tag"] in ("ul", "ol"):
        return "li"
    return None


def _in_excluded_ancestor(el: dict) -> bool:
    p = el.get("parent")
    while p is not None:
        if p["tag"] in _EXCLUDE_ANCESTOR_TAGS:
            return True
        p = p.get("parent")
    return False


def _field_name_for(el: dict, used: set[str]) -> str:
    tag = el["tag"]
    classes = [c for c in (el.get("classes") or ()) if c.lower() not in _GENERIC_CLASSES]
    raw = sorted(classes)[0] if classes else None
    if raw:
        base = _slug(raw, "field")
    else:
        base = {"h1": "title", "h2": "title", "h3": "title", "h4": "title",
                "h5": "title", "h6": "title", "a": "link", "img": "image",
                "time": "time", "p": "text", "span": "text",
                "strong": "text", "em": "text", "small": "text",
                "code": "code"}.get(tag, tag)
    return _unique_name(base, used)


def _card_selector_for(el: dict, root: dict) -> str | None:
    """卡内字段选择器：有 id/class 用原写法；无 class/id 用 tag/路径补全。

    例如 ``<h3><a href=...>书名</a></h3>`` 这类没有 class/id 的常见结构，
    生成 ``article.product_pod h3 a`` 这样的后代路径，而不是直接丢弃。
    """
    direct = _selector_for(el)
    if direct:
        return direct
    parts: list[str] = []
    cur = el
    while cur is not None and cur is not root:
        parent = cur.get("parent")
        if parent is None:
            break
        classes = [c for c in (cur.get("classes") or ())
                   if c.lower() not in _GENERIC_CLASSES]
        if cur.get("id"):
            parts.append(f"{cur['tag']}#{cur['id']}")
            break
        if classes:
            parts.append(_selector_for(cur) or cur["tag"])
            break
        siblings = [c for c in (parent.get("children") or [])
                    if c.get("tag") == cur.get("tag")]
        idx = next((i for i, c in enumerate(siblings, 1) if c is cur), 1)
        seg = cur["tag"]
        if len(siblings) > 1:
            seg += f":nth-of-type({idx})"
        parts.append(seg)
        cur = parent
    if not parts:
        return None
    return " ".join(reversed(parts))


def _node_is_ancestor(anc: dict, node: dict) -> bool:
    p = node.get("parent")
    while p is not None:
        if p is anc:
            return True
        p = p.get("parent")
    return False


def _candidate_tokens(cand: dict) -> set[str]:
    raw = [c for c in (cand.get("classes") or ())]
    raw.append(cand.get("attr") or "")
    raw.append(cand.get("selector") or "")
    raw.append(cand.get("tag") or "")
    return {t for t in re.split(r"[^a-z0-9]+", " ".join(raw).lower()) if t}


def _card_field_priority(cand: dict) -> int:
    tokens = _candidate_tokens(cand)
    if cand.get("tag") in _HEADING_TAGS or "title" in tokens or tokens & _HEADING_TAGS:
        return 100
    if cand.get("attr") == "href" or tokens & {"link", "href", "url"}:
        return 90
    if cand.get("attr") == "src" or cand.get("tag") == "img" or tokens & {
            "image", "img", "thumbnail", "thumb", "photo", "cover", "avatar"}:
        return 80
    if tokens & {"price", "amount", "cost", "fee", "money"}:
        return 75
    if tokens & {"time", "date", "datetime", "published", "updated"}:
        return 65
    if tokens & {"stock", "availability", "status"}:
        return 55
    if tokens & {"rating", "star", "stars", "score"}:
        return 45
    return 10


def _card_field_name(cand: dict, used: set[str]) -> str:
    classes = [c for c in (cand.get("classes") or ())
               if c.lower() not in _GENERIC_CLASSES]
    if classes:
        base = _slug(sorted(classes)[0], "field")
    else:
        tag = cand.get("tag")
        attr = cand.get("attr")
        if attr == "href":
            base = "link"
        elif attr == "src" or tag == "img":
            base = "image"
        elif attr == "title" or tag in _HEADING_TAGS:
            base = "title"
        elif tag == "a" and _candidate_tokens(cand) & _HEADING_TAGS:
            base = "title"
        elif tag == "a":
            base = "link_text"
        elif tag == "time":
            base = "time"
        elif tag in ("p", "span"):
            base = "text"
        else:
            base = _slug(tag or "field", "field")
    return _unique_name(base, used)


def _card_collection(group: list[dict], selector: str, html: str,
                     base_url: str | None = None) -> dict | None:
    from fd_open_data_mcp.user_target import extract_rows

    items = group[:5]  # 用前 5 条抽样推断字段，真实行数由 extract_rows 决定
    per_item: list[dict[str, dict]] = []
    for item in items:
        item_text = _clean(" ".join(item["text"]))
        seen: dict[str, dict] = {}

        def add_candidate(el, sel, *, value, attr=None, tag=None):
            val = ((value or "").strip()
                   if attr and attr.lower() in _URL_VALUE_ATTRS
                   else _clean(value or ""))
            if not val:
                return
            key = sel + (f"@{attr}" if attr else "")
            if key in seen:
                return
            classes = [c for c in (el.get("classes") or ())
                       if c.lower() not in _GENERIC_CLASSES]
            seen[key] = {
                "key": key, "selector": sel, "attr": attr,
                "tag": tag or el.get("tag") or "",
                "classes": tuple(classes), "value": val,
                "node": el, "has_class": bool(el.get("id") or classes),
            }

        for el in _walk_descendants(item):
            if _in_excluded_ancestor(el):
                continue
            tag = el.get("tag") or ""
            attrs = el.get("attrs") or {}
            classes = [c for c in (el.get("classes") or ())
                       if c.lower() not in _GENERIC_CLASSES]
            has_attr_selector = bool(el.get("id") or classes)
            sel = _card_selector_for(el, item)
            if not sel:
                continue
            text = _clean(" ".join(el["text"]))
            if text and text == item_text:
                continue  # 抽到整张卡片文本的包装层
            if len(text) > 240:
                continue
            if tag not in ("img",) and not has_attr_selector and tag not in _CARD_FIELD_TAGS:
                continue

            if tag == "img":
                picked = _image_src_candidate(attrs)
                if picked:
                    src, src_attr = picked
                    add_candidate(el, sel, value=src, attr=src_attr)
                continue

            if tag == "a":
                href = (attrs.get("href") or "").strip()
                if href and not href.lower().startswith(
                        ("#", "javascript:", "mailto:", "tel:")):
                    add_candidate(el, sel, value=href, attr="href")
                title_attr = (attrs.get("title") or "").strip()
                # title 属性通常承载链接完整标题（列表卡片常把可见文案截断成
                # 「A Light in the ...」）；有 title 就统一抽它，避免同卡片不同
                # 条目出现「有的抽文本、有的抽属性」导致字段不一致。
                if title_attr:
                    add_candidate(el, sel, value=title_attr, attr="title")
                elif text and text.lower() in _LINK_TEXTS:
                    continue  # 「详情/更多」这类泛按钮文案
                elif text:
                    add_candidate(el, sel, value=text)
                continue

            if text:
                add_candidate(el, sel, value=text)
        per_item.append(seen)
    if not per_item:
        return None

    key_counts: dict[str, int] = {}
    for seen in per_item:
        for key in seen:
            key_counts[key] = key_counts.get(key, 0) + 1

    candidates: list[dict] = []
    for key, count in key_counts.items():
        if count < 2 or count < len(items) - 1:
            continue
        samples = [seen[key] for seen in per_item if key in seen]
        vals = [s["value"] for s in samples if s["value"]]
        if not vals or len(set(vals)) <= 1:
            continue
        if samples[0]["tag"] == "a" and samples[0]["attr"] is None and all(
                v.lower() in _LINK_TEXTS for v in vals):
            continue
        first = samples[0]
        nodes_by_item = {i: seen[key]["node"] for i, seen in enumerate(per_item)
                         if key in seen}
        candidates.append({
            "key": key, "selector": first["selector"], "attr": first["attr"],
            "tag": first["tag"], "classes": first["classes"],
            "count": count, "has_class": first["has_class"],
            "samples": samples, "vals": vals, "nodes_by_item": nodes_by_item,
            "wrapper": False,
        })
    if not candidates:
        return None

    # 父容器降权：包含 ≥2 个可抽子字段、或与子字段语义重叠（如
    # div.product_price 内含 p.price_color）、或标题容器内含 <a> 字段。
    for cand in candidates:
        descendants: list[dict] = []
        for other in candidates:
            if other is cand:
                continue
            common = set(cand["nodes_by_item"]) & set(other["nodes_by_item"])
            if any(_node_is_ancestor(cand["nodes_by_item"][i],
                                     other["nodes_by_item"][i]) for i in common):
                descendants.append(other)
        if not descendants:
            continue
        if cand["tag"] in _HEADING_TAGS:
            cand["wrapper"] = True
        elif len(descendants) >= 2:
            cand["wrapper"] = True
        else:
            tokens_a = _candidate_tokens(cand)
            tokens_b = _candidate_tokens(descendants[0])
            if tokens_a & tokens_b:
                cand["wrapper"] = True

    candidates = [c for c in candidates if not c["wrapper"]]
    candidates.sort(key=lambda c: (
        -c["count"], -_card_field_priority(c), not c["has_class"],
        len(c["selector"]), c["selector"], c["attr"] or "",
    ))

    # 完全相同的值元组只留语义优先级最高/最靠前的一个字段
    seen_values: set[tuple] = set()
    deduped: list[dict] = []
    for cand in candidates:
        val_tuple = tuple(cand["vals"])
        if val_tuple in seen_values:
            continue
        seen_values.add(val_tuple)
        deduped.append(cand)
    candidates = deduped
    if not candidates:
        return None

    used: set[str] = set()
    fields = []
    for cand in candidates[:8]:
        name = _card_field_name(cand, used)
        field = {"name": name, "selector": cand["selector"]}
        if cand["attr"]:
            field["attr"] = cand["attr"]
        fields.append(field)
    try:
        all_rows = extract_rows(html, fields, item_selector=selector,
                                max_rows=1000, base_url=base_url)
    except Exception:  # noqa: BLE001
        return None
    if not all_rows:
        return None
    return {
        "mode": "cards",
        "item_selector": selector,
        "fields": fields,
        "preview_rows": all_rows[:3],
        "row_count": len(all_rows),
        "sample_size": len(group),
    }

def _single_row_field_candidates(parser: "_StructureParser") -> list[dict]:
    """单行页面（详情页等）的字段候选：带 class/id 或语义标题的唯一元素。"""
    tag_counts: dict[str, int] = {}
    for el in parser.elements:
        tag_counts[el["tag"]] = tag_counts.get(el["tag"], 0) + 1
    candidates: list[dict] = []
    seen_selectors: set[str] = set()
    for el in parser.elements:
        tag = el.get("tag") or ""
        if tag not in _CANDIDATE_TAGS and tag not in _HEADING_TAGS and tag != "img":
            continue
        if _in_excluded_ancestor(el):
            continue
        classes = [c for c in (el.get("classes") or ())
                   if c.lower() not in _GENERIC_CLASSES]
        sel = _selector_for(el)
        if not sel:
            if tag in ("h1", "h2", "h3") and tag_counts.get(tag) == 1:
                sel = tag
            else:
                continue
        if not el.get("id") and not classes and tag not in ("h1", "h2", "h3", "time"):
            continue
        if sel in seen_selectors:
            continue
        attr = None
        if tag == "img":
            picked = _image_src_candidate(el.get("attrs") or {})
            if not picked:
                continue
            text, attr = picked[0], picked[1]
        else:
            text = _clean(" ".join(el.get("text") or []))
        if not text or len(text) > 240:
            continue
        seen_selectors.add(sel)
        candidates.append({
            "selector": sel, "tag": tag, "classes": tuple(classes),
            "attr": attr, "text": text, "node": el,
        })
    candidates.sort(key=lambda c: (
        -_card_field_priority(c), len(c["selector"]), c["selector"],
    ))
    chosen: list[dict] = []
    for cand in candidates:
        node = cand["node"]
        if any(c["node"] is node or _node_is_ancestor(c["node"], node)
               or _node_is_ancestor(node, c["node"]) for c in chosen):
            continue
        chosen.append(cand)
        if len(chosen) >= 6:
            break
    return chosen


def _collect_repeat_groups(parser: _StructureParser) -> list[tuple[str, list[dict]]]:
    groups: list[tuple[str, list[dict]]] = []
    for parent in parser.elements:
        by_sig: dict[tuple, list[dict]] = {}
        for child in parent.get("children", []):
            if _in_excluded_ancestor(child):
                continue
            sig = (child["tag"], child.get("id", ""), tuple(sorted(child.get("classes") or ())))
            by_sig.setdefault(sig, []).append(child)
        for sig, items in by_sig.items():
            if len(items) < 2:
                continue
            tag, el_id, _ = sig
            if el_id:
                continue
            selector = _is_repeated_container(items[0], parent)
            if not selector:
                continue
            avg_len = sum(len(_clean(" ".join(it["text"]))) for it in items) / len(items)
            if avg_len <= 0 or avg_len > 800:
                continue
            groups.append((selector, items))
    return groups


def _kv_field_name(raw_key: str, used: set[str]) -> str:
    base = _clean(raw_key)
    base = re.sub(r"[^0-9A-Za-z_\u4e00-\u9fff-]+", "_", base).strip("_")[:40]
    return _unique_name(base or "field", used)


def _kv_table_spec(table: dict) -> dict | None:
    """详情页键值规格表：每行 ``<th>键</th><td>值</td>`` → 拍平成单行字段。"""
    rows = table.get("rows") or []
    if len(rows) < 2:
        return None
    tags_rows = table.get("rows_tags") or []
    raw_tags = table.get("rows_raw_tags") or []
    rows_in_thead = table.get("rows_in_thead") or []
    first_tags = raw_tags[0] if raw_tags else (tags_rows[0] if tags_rows else [])
    if first_tags and all(t == "th" for t in first_tags):
        return None  # 正常列表的表头行，不是键值表
    if rows_in_thead and rows_in_thead[0]:
        return None
    pairs = []
    for i, row in enumerate(rows[:80]):
        row_tags = raw_tags[i] if i < len(raw_tags) else (
            tags_rows[i] if i < len(tags_rows) else [])
        if len(row) < 2 or not row_tags or row_tags[0] != "th":
            return None
        key = _clean(row[0])
        if not key:
            return None
        value_idx = None
        for ci in range(1, len(row)):
            tag = row_tags[ci] if ci < len(row_tags) else ""
            if tag == "td" and _clean(row[ci]):
                value_idx = ci
                break
        if value_idx is None:
            return None
        pairs.append((i, key, value_idx, _clean(row[value_idx]), row_tags))
        if len(pairs) >= 12:
            break
    if len(pairs) < 2:
        return None
    keys = [p[1] for p in pairs]
    if len(keys) != len(set(keys)):
        return None
    table_sel = _table_selector(table)
    tr_indices = table.get("rows_tr_idx") or []
    used: set[str] = set()
    fields: list[dict] = []
    preview: dict = {}
    for i, key, vidx, val, row_tags in pairs:
        tr_idx = tr_indices[i] if i < len(tr_indices) else (i + 1)
        cell_tag = row_tags[vidx] if vidx < len(row_tags) and row_tags[vidx] else "td"
        nth = sum(1 for t in row_tags[:vidx + 1] if t == cell_tag) or 1
        selector = f"{table_sel} tr:nth-of-type({tr_idx}) {cell_tag}:nth-of-type({nth})"
        name = _kv_field_name(key, used)
        fields.append({"name": name, "selector": selector})
        preview[name] = val
    return {"fields": fields, "preview_row": preview, "row_count": len(pairs)}


def _script_selector(el: dict) -> str:
    if el.get("id"):
        return f"script#{el['id']}"
    root = el
    while root.get("parent") is not None:
        root = root["parent"]
    return _path_selector_to(el, root)


def _embedded_json_analysis(parser: _StructureParser) -> tuple[str, dict] | None:
    """扫描 JSON/JSON-LD/__NEXT_DATA__ 脚本，挑一个结构最丰富的分析结果。"""
    best = None
    best_score = 0
    for el in parser.elements:
        if el.get("tag") != "script":
            continue
        attrs = el.get("attrs") or {}
        typ = (attrs.get("type") or "").lower()
        el_id = (el.get("id") or "").strip()
        if "json" not in typ and el_id not in (
                "__NEXT_DATA__", "__INITIAL_STATE__", "__APOLLO_STATE__"):
            continue
        raw = "".join(el.get("text") or []).strip()
        if not raw or len(raw) > 2_000_000:
            continue
        parsed = try_parse_json_text(raw)
        if parsed is JSON_MISSING:
            continue
        sel = _script_selector(el)
        res = analyze_json_payload(parsed, script_selector=sel)
        coll = res.get("suggested_collection")
        if coll:
            score = coll["row_count"] * (10 + len(coll["fields"]))
        else:
            score = len(res.get("suggested_extraction_spec") or []) + (
                5 if res.get("preview_rows") else 0)
        if score > best_score:
            best_score, best = score, (sel, res)
    return best


def analyze_html(html: str, *, max_tables: int = 5, max_candidates: int = 12,
                 base_url: str | None = None) -> dict:
    """从 HTML 里抽结构证据 + 初始字段建议（纯函数，不联网）。

    除了兼容旧契约的 ``suggested_extraction_spec``，还识别两类多行列表：
    带表头的数据表（``mode=table``）与重复卡片/条目（``mode=cards``），放在
    ``suggested_collection`` 里并附前 3 行 ``preview_rows`` 作为「先证可用」样本。
    详情页键值规格表会拍平成单行字段；HTML 结构弱时回退分析嵌入式 JSON 脚本。
    """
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
            "selector": _table_selector(table),
        })

    # 键值规格表优先于列表/卡片：详情页常见「价格：199 / 材质：棉」拍平成单行。
    kv_spec = None
    for table in sorted(parser.tables,
                        key=lambda t: (len(t["rows"]),
                                       max((len(r) for r in t["rows"]), default=0)),
                        reverse=True):
        kv_spec = _kv_table_spec(table)
        if kv_spec:
            break
    if kv_spec:
        pagination = _next_link_candidate(parser, base_url=base_url)
        return {
            "title": title,
            "tables": tables,
            "field_candidates": [],
            "suggested_extraction_spec": kv_spec["fields"],
            "suggested_collection": None,
            "suggested_item_selector": None,
            "suggested_fields": None,
            "suggested_pagination": pagination,
            "preview_rows": [kv_spec["preview_row"]],
            "json_script_selector": None,
        }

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

    # 多行集合优先：数据表（有表头 + ≥2 数据行）→ 重复卡片/条目。
    collection = None
    for table in sorted(parser.tables,
                        key=lambda t: (len(t["rows"]),
                                       max((len(r) for r in t["rows"]), default=0)),
                        reverse=True):
        collection = _table_collection(table, html, base_url=base_url)
        if collection:
            break
    if collection is None:
        best = None
        best_score = 0
        for selector, items in _collect_repeat_groups(parser):
            col = _card_collection(items, selector, html, base_url=base_url)
            if not col:
                continue
            score = len(items) * len(col["fields"])
            if score > best_score:
                best, best_score = col, score
        collection = best

    if collection is None and len(suggested) < 5:
        existing = {f.get("selector") for f in suggested}
        for cand in _single_row_field_candidates(parser):
            if len(suggested) >= 5:
                break
            if cand["selector"] in existing:
                continue
            name = _field_name_for(cand, used_names)
            field = {"name": name, "selector": cand["selector"]}
            if cand.get("attr"):
                field["attr"] = cand["attr"]
            suggested.append(field)
            existing.add(cand["selector"])

    pagination = _next_link_candidate(parser, base_url=base_url)
    result = {
        "title": title,
        "tables": tables,
        "field_candidates": candidates,
        "suggested_extraction_spec": suggested,
        "suggested_collection": collection,
        "suggested_item_selector": collection["item_selector"] if collection else None,
        "suggested_fields": collection["fields"] if collection else None,
        "suggested_pagination": pagination,
        "preview_rows": collection["preview_rows"] if collection else [],
        "json_script_selector": None,
    }
    if collection is None and len(suggested) <= 1:
        embedded = _embedded_json_analysis(parser)
        if embedded:
            sel, jres = embedded
            if jres.get("suggested_collection") or jres.get("suggested_extraction_spec"):
                coll = jres.get("suggested_collection")
                if coll:
                    coll = dict(coll)
                    coll["json_script_selector"] = sel
                result["suggested_extraction_spec"] = jres.get("suggested_extraction_spec") or []
                result["suggested_collection"] = coll
                result["suggested_item_selector"] = jres.get("suggested_item_selector")
                result["suggested_fields"] = jres.get("suggested_fields")
                result["suggested_pagination"] = (
                    jres.get("suggested_pagination") or result["suggested_pagination"])
                result["preview_rows"] = jres.get("preview_rows") or []
                result["json_script_selector"] = sel
                result["title"] = result["title"] or jres.get("title")
    return result

# ── 抓取（安全闸 + 连接钉 IP + robots + 逐跳重定向复核）────────────────────
def _nth_of_type_part(el: dict) -> str:
    parent = el.get("parent")
    siblings = ([c for c in (parent.get("children") or [])
                 if c.get("tag") == el.get("tag")] if parent else [el])
    idx = next((i for i, c in enumerate(siblings, 1) if c is el), 1)
    seg = el.get("tag") or "a"
    if len(siblings) > 1:
        seg += f":nth-of-type({idx})"
    return seg


def _path_selector_to(el: dict, anchor: dict) -> str:
    """从 el 向上构建到 anchor（含）的结构化选择器，用于分页容器内定位下一页。"""
    parts: list[str] = []
    cur = el
    while cur is not None:
        if cur is anchor:
            if cur.get("id"):
                parts.append(f"{cur['tag']}#{cur['id']}")
            else:
                classes = sorted(cur.get("classes") or ())
                seg = cur.get("tag") or "div"
                if classes:
                    seg += "." + ".".join(classes)
                else:
                    seg = _nth_of_type_part(cur)
                parts.append(seg)
            break
        if cur is not el and cur.get("id"):
            parts.append(f"{cur['tag']}#{cur['id']}")
            break
        parts.append(_nth_of_type_part(cur))
        cur = cur.get("parent")
    return " ".join(reversed(parts))


def _nearest_pager_ancestor(el: dict, max_depth: int = 4) -> dict | None:
    p = el.get("parent")
    depth = 0
    while p is not None and depth < max_depth:
        attrs = p.get("attrs") or {}
        text = " ".join([
            (p.get("id") or "").lower(),
            *[c.lower() for c in (p.get("classes") or ())],
            (attrs.get("aria-label") or "").lower(),
            (attrs.get("role") or "").lower(),
        ])
        if re.search(r"(^|[-_ ])(pag(es|ination|er|ing)?|fenye|page[-_]?(nav|wrap|links|numbers|bar))($|[-_ ])", text):
            return p
        p = p.get("parent")
        depth += 1
    return None


def _label_says_next(label: str) -> bool:
    label = (label or "").strip().lower()
    if not label:
        return False
    return bool(re.search(r"(^|[^a-z])next([^a-z]|$)", label)) or "下一页" in label or "下页" in label


_PAGE_QUERY_KEYS = {
    "page", "p", "pageno", "pagenum", "pageindex", "pn", "pg",
    "curpage", "currentpage", "page_no", "page_num", "page_index",
}
_NEXT_DATA_ATTRS = ("href", "data-href", "data-url", "data-next", "data-next-url",
                    "data-page-url", "data-pageurl", "data-link")
_LOAD_MORE_CLASS_RE = re.compile(
    r"(^|[-_])(load|show|view)[-_]?more($|[-_])|loadmore|btn[-_]more|more[-_]btn", re.I)
_LOAD_MORE_TEXT_RE = re.compile(
    r"load\s*more|show\s*more|view\s*more|加载更多|查看更多|显示更多", re.I)


def _usable_link_value(value) -> str | None:
    raw = (value or "").strip()
    if not raw or raw.startswith("#") or raw.lower().startswith(
            ("javascript:", "mailto:", "tel:")):
        return None
    if raw.lower() in {"true", "false", "1", "0", "null", "none"}:
        return None
    return raw


def _usable_option_value(value) -> str | None:
    raw = (value or "").strip()
    if not raw or raw.startswith("#") or raw.lower().startswith(
            ("javascript:", "mailto:", "tel:")):
        return None
    return raw


def _usable_href_from_attrs(attrs: dict, *, allow_data: bool = True) -> str | None:
    attr_names = _NEXT_DATA_ATTRS if allow_data else ("href",)
    for name in attr_names:
        val = _usable_link_value(attrs.get(name))
        if val:
            return val
    return None


def _page_num_from_url(url: str | None) -> int | None:
    if not url:
        return None
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True):
        if k.strip().lower() in _PAGE_QUERY_KEYS and re.fullmatch(r"\d{1,5}", v.strip()):
            return int(v.strip())
    path = parsed.path or ""
    m = re.search(r"/(?:page|p)/(\d+)(?:/|$)", path, re.I)
    if m:
        return int(m.group(1))
    m = re.search(r"(?:^|[-_/])page[-_]?(\d+)(?:\.html?)?$", path, re.I)
    if m:
        return int(m.group(1))
    return None


def _visible_current_page(parser: "_StructureParser") -> int | None:
    current_classes = {"active", "current", "selected", "is-active", "is-current",
                       "on", "cur"}
    for el in parser.elements:
        attrs = el.get("attrs") or {}
        classes = {c.lower() for c in (el.get("classes") or ())}
        aria = (attrs.get("aria-current") or "").lower()
        is_current = (aria in ("page", "true") or bool(classes & current_classes))
        if not is_current:
            continue
        text = _clean(" ".join(el.get("text") or []))
        if re.fullmatch(r"\d{1,5}", text):
            return int(text)
    return None


def _pager_selector(el: dict, pager_ancestor: dict | None,
                    preferred_classes: list[str] | None = None) -> str | None:
    tag = el.get("tag") or "a"
    parent = el.get("parent") or None
    if el.get("id"):
        return f"{tag}#{el['id']}"
    if preferred_classes:
        token = sorted(preferred_classes, key=lambda c: (len(c), c))[0]
        if re.fullmatch(r"[A-Za-z0-9_-]+", token):
            return f"{tag}.{token}"
    rel = ((el.get("attrs") or {}).get("rel") or "").lower().split()
    if tag == "a" and "next" in rel and rel == ["next"]:
        return "a[rel=next]"
    parent_next = False
    if parent:
        parent_classes = [c.lower() for c in (parent.get("classes") or [])]
        parent_id = (parent.get("id") or "").lower()
        parent_next = bool(
            parent_id == "next" or "next" in parent_id.split("-")
            or "next" in parent_id.split("_")
            or any(c in {"next", "nextpage", "next-page", "page-next",
                         "pager-next", "pagination-next", "next-btn",
                         "next-link"} or re.search(r"(^|[-_])next($|[-_])", c)
                   for c in parent_classes)
        )
    if parent_next and parent:
        parent_sel = None
        if parent.get("id"):
            parent_sel = f"{parent.get('tag', 'div')}#{parent['id']}"
        elif parent.get("classes"):
            token = sorted(parent["classes"], key=lambda c: (len(c), c))[0]
            if re.fullmatch(r"[A-Za-z0-9_-]+", token):
                parent_sel = f"{parent.get('tag', 'div')}.{token}"
        if parent_sel:
            siblings = [c for c in (parent.get("children") or [])
                        if c.get("tag") == tag]
            idx = next((i for i, c in enumerate(siblings, 1) if c is el), 1)
            return f"{parent_sel} {tag}:nth-of-type({idx})"
    if pager_ancestor is not None:
        return _path_selector_to(el, pager_ancestor)
    if parent:
        parent_sel = None
        if parent.get("id"):
            parent_sel = f"{parent.get('tag', 'div')}#{parent['id']}"
        elif parent.get("classes"):
            token = sorted(parent["classes"], key=lambda c: (len(c), c))[0]
            if re.fullmatch(r"[A-Za-z0-9_-]+", token):
                parent_sel = f"{parent.get('tag', 'div')}.{token}"
        if parent_sel:
            siblings = [c for c in (parent.get("children") or [])
                        if c.get("tag") == tag]
            idx = next((i for i, c in enumerate(siblings, 1) if c is el), 1)
            return f"{parent_sel} {tag}:nth-of-type({idx})"
    root = el
    while root.get("parent") is not None:
        root = root["parent"]
    return _path_selector_to(el, root)


def _select_pager_candidate(el: dict, base_url: str | None) -> dict | None:
    attrs = el.get("attrs") or {}
    hint = " ".join([
        (el.get("id") or ""),
        attrs.get("name") or "",
        *[c for c in (el.get("classes") or ())],
    ]).lower()
    in_pager = _nearest_pager_ancestor(el) is not None
    if not re.search(r"(pag(e|es|ing|er)|fenye)", hint) and not in_pager:
        return None
    if re.search(r"(page[-_]?size|per[-_]?page|limit|pagesize)", hint):
        return None
    options = [c for c in (el.get("children") or []) if c.get("tag") == "option"]
    if len(options) < 2:
        return None
    usable = []
    for opt in options:
        raw = ((opt.get("attrs") or {}).get("value") or "").strip()
        if not raw:
            raw = _clean(" ".join(opt.get("text") or []))
        if not _usable_option_value(raw):
            continue
        usable.append((opt, raw))
    if len(usable) < 2:
        return None
    selected_idx = next(
        (i for i, opt in enumerate(options)
         if (opt.get("attrs") or {}).get("selected") is not None), None)
    next_raw = None
    if selected_idx is not None:
        for opt in options[selected_idx + 1:]:
            raw = ((opt.get("attrs") or {}).get("value") or "").strip()
            if not raw:
                raw = _clean(" ".join(opt.get("text") or []))
            if _usable_option_value(raw):
                next_raw = raw
                break
    else:
        current = _page_num_from_url(base_url) or (1 if base_url else None)
        if current is not None:
            candidates = []
            for i, (opt, raw) in enumerate(usable):
                num = int(raw) if raw.isdigit() else _page_num_from_url(
                    urllib.parse.urljoin(base_url or "", raw))
                if num is not None and num > current:
                    candidates.append((num, i, raw))
            if candidates:
                next_raw = min(candidates, key=lambda x: (x[0], x[1]))[2]
        if next_raw is None:
            next_raw = usable[1][1]
    if next_raw is None:
        return None
    select_sel = None
    if el.get("id"):
        select_sel = f"select#{el['id']}"
    elif attrs.get("name"):
        name = attrs["name"].strip()
        if re.fullmatch(r"[A-Za-z0-9_-]+", name):
            select_sel = f"select[name={name}]"
    if not select_sel:
        pager_ancestor = _nearest_pager_ancestor(el)
        if pager_ancestor is not None:
            select_sel = _path_selector_to(el, pager_ancestor)
        else:
            root = el
            while root.get("parent") is not None:
                root = root["parent"]
            select_sel = _path_selector_to(el, root)
    sample = next_raw
    template = attrs.get("data-url-template") or attrs.get("data-href-template") or ""
    if template and ("{value}" in template or "%s" in template):
        template = template.replace("{value}", next_raw) if "{value}" in template else template % next_raw
        sample = urllib.parse.urljoin(base_url or "", template)
    elif next_raw.isdigit():
        name = attrs.get("name") or "page"
        if base_url:
            parsed = urllib.parse.urlsplit(base_url)
            q = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
            q[name] = next_raw
            sample = urllib.parse.urlunsplit((
                parsed.scheme, parsed.netloc, parsed.path,
                urllib.parse.urlencode(q), parsed.fragment))
        else:
            sample = f"?{name}={next_raw}"
    else:
        sample = urllib.parse.urljoin(base_url or "", next_raw)
    return {"next_selector": select_sel, "sample_next_href": sample,
            "text": f"select:{next_raw}"[:40]}


def _next_link_candidate(parser: "_StructureParser", *,
                         base_url: str | None = None) -> dict | None:
    """从页面链接/控件里找「下一页」候选，并给出可复用的选择器。

    信号优先级：rel=next / next 类或文案 / load more / head link；无显式 next 时
    回退数字页码列表（按当前页推断下一个页码）、``<select>`` 页码下拉；
    并支持按钮/元素的 ``data-href`` / ``data-url`` / ``data-next`` 等属性。
    """
    head_next = None
    select_candidate = None
    more_candidate = None
    numbered: list[dict] = []
    for el in parser.elements:
        tag = el.get("tag") or ""
        attrs = el.get("attrs") or {}
        if tag == "select":
            if select_candidate is None:
                select_candidate = _select_pager_candidate(el, base_url)
            continue
        if tag == "link":
            href = _usable_link_value(attrs.get("href"))
            rel = (attrs.get("rel") or "").lower().split()
            if href and "next" in rel and head_next is None:
                head_next = {"next_selector": "link[rel=next]",
                             "sample_next_href": href, "text": None}
            continue
        if tag not in ("a", "button", "div", "li", "span"):
            continue
        allow_data = tag != "a" or True
        data_href = _usable_href_from_attrs(attrs, allow_data=allow_data)
        is_anchor = tag == "a"
        if tag not in ("a", "button"):
            if not data_href:
                continue
        classes_l = [c.lower() for c in (el.get("classes") or ())]
        disabled = (attrs.get("disabled") is not None or
                    (attrs.get("aria-disabled") or "").lower() == "true" or
                    any(c in ("disabled", "is-disabled") for c in classes_l))
        text = _clean(" ".join(el.get("text") or [])).lower()
        pager_ancestor = _nearest_pager_ancestor(el)
        in_pager = pager_ancestor is not None
        # 数字页码链接（无显式 next 时的回退）
        if is_anchor and data_href and not disabled and len(text) <= 4 and re.fullmatch(r"\d{1,5}", text):
            href_abs = urllib.parse.urljoin(base_url, data_href) if base_url else data_href
            href_page = _page_num_from_url(href_abs)
            parent = el.get("parent") or {}
            numeric_siblings = [c for c in (parent.get("children") or [])
                                if c.get("tag") == "a" and re.fullmatch(
                                    r"\d{1,5}", _clean(" ".join(c.get("text") or [])))]
            pager_like = in_pager or href_page is not None or len(numeric_siblings) >= 2
            if pager_like:
                numbered.append({
                    "page": int(text), "href": data_href, "el": el,
                    "pager": pager_ancestor, "text": text,
                })
        # 无可用 URL 的控件无法翻页（纯 JS 按钮跳过）
        if not data_href or disabled:
            continue
        if tag not in ("a", "button") and not (
                text or any(c in ("next", "load-more", "loadmore") for c in classes_l)
                or in_pager):
            continue
        rel = (attrs.get("rel") or "").lower().split()
        parent = el.get("parent") or {}
        parent_classes = [c.lower() for c in (parent.get("classes") or [])]
        parent_id = (parent.get("id") or "").lower()
        parent_next = bool(
            parent_id == "next" or "next" in parent_id.split("-")
            or "next" in parent_id.split("_")
            or any(c in {"next", "nextpage", "next-page", "page-next",
                         "pager-next", "pagination-next", "next-btn",
                         "next-link"} or re.search(r"(^|[-_])next($|[-_])", c)
                   for c in parent_classes)
        )
        next_classes = [c for c in classes_l if c in {
            "next", "nextpage", "next-page", "page-next", "pager-next",
            "pagination-next", "next-btn", "next-link",
        } or re.search(r"(^|[-_])next($|[-_])", c)]
        chinese_next = text in {"下一页", "下页"}
        other_text = text in {
            "next", "next page", "next ›", "next »", "next >", "›", "»", ">",
        }
        aria_next = _label_says_next(attrs.get("aria-label") or "")
        title_next = _label_says_next(attrs.get("title") or "")
        strong = ("next" in rel or bool(next_classes) or parent_next
                  or chinese_next or aria_next or title_next
                  or (other_text and (in_pager or tag == "button")))
        more_classes = [c for c in classes_l if _LOAD_MORE_CLASS_RE.search(c)]
        more_text = bool(_LOAD_MORE_TEXT_RE.search(text))
        is_more = bool(more_classes or more_text)
        if not strong and not is_more:
            continue
        preferred = next_classes
        selector = None
        if el.get("id"):
            selector = f"{tag}#{el['id']}"
        elif preferred:
            token = sorted(preferred, key=lambda c: (len(c), c))[0]
            if re.fullmatch(r"[A-Za-z0-9_-]+", token):
                selector = f"{tag}.{token}"
        if not selector and "next" in rel and rel == ["next"] and tag == "a":
            selector = "a[rel=next]"
        if not selector:
            selector = _pager_selector(el, pager_ancestor, preferred)
        if not selector:
            continue
        cand = {"next_selector": selector, "sample_next_href": data_href,
                "text": text[:40] or None}
        if strong:
            return cand
        if is_more and more_candidate is None:
            more_candidate = cand

    if head_next:
        return head_next
    if numbered:
        current = _visible_current_page(parser)
        if current is None:
            current = _page_num_from_url(base_url) if base_url else None
        if current is None and base_url:
            current = 1
        pages: dict[int, dict] = {}
        for item in numbered:
            pages.setdefault(item["page"], item)
        ordered = [pages[k] for k in sorted(pages)]
        chosen = None
        if current is not None:
            greater = [it for it in ordered if it["page"] > current]
            if greater:
                chosen = greater[0]
        else:
            if len(ordered) >= 2:
                chosen = ordered[1] if ordered[0]["page"] == 1 else ordered[0]
        if chosen is not None:
            # 数字页码没有稳定的「下一页」锚点（当前页常被替换成 span，锚点序号会漂移），
            # 返回分页容器选择器，由运行期按当前 URL 页码动态选下一个更大的页码链接。
            container = chosen.get("pager")
            if container is None:
                parent = chosen["el"].get("parent")
                siblings = [c for c in (parent.get("children") or [])
                            if c.get("tag") == "a" and re.fullmatch(
                                r"\d{1,5}", _clean(" ".join(c.get("text") or [])))] if parent else []
                if parent is not None and len(siblings) >= 2:
                    container = parent
            if container is not None and container is not chosen["el"]:
                selector = _selector_for(container)
                if not selector:
                    root = container
                    while root.get("parent") is not None:
                        root = root["parent"]
                    selector = _path_selector_to(container, root)
            else:
                selector = _pager_selector(chosen["el"], chosen["pager"], None)
            if selector:
                return {"next_selector": selector,
                        "sample_next_href": chosen["href"],
                        "text": chosen["text"] or None}
    if select_candidate:
        return select_candidate
    return more_candidate
def _fetch_html(url: str, *, client=None, respect_robots: bool = True,
                resolver=None, max_redirects: int = _MAX_REDIRECTS) -> dict:
    import httpx

    verdict = check_target(url, resolver=resolver)
    if not verdict["ok"]:
        return {"ok": False, "stage": "safety", "reason": verdict["reason"],
                "requests_sent": 0, "final_url": url, "resolved_ips": verdict.get("resolved_ips", [])}

    own_client = client is None
    if own_client:
        # 与 fetch_and_extract 同一安全口径：连接钉在 check_target 校验过的 IP，
        # 避免校验后再次 DNS 解析被重绑定到私网。
        from fd_open_data_mcp.user_target import _PinnedBackend, _pins_for, _response_text
        pins = _pins_for(url, verdict.get("resolved_ips", []))
        import httpcore
        transport = httpx.HTTPTransport()
        transport._pool = httpcore.ConnectionPool(
            network_backend=_PinnedBackend(pins))
        client = httpx.Client(transport=transport, follow_redirects=False,
                              timeout=20.0)
    else:
        from fd_open_data_mcp.user_target import _pins_for, _response_text
        pins = _pins_for(url, verdict.get("resolved_ips", []))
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
                pins.update(_pins_for(nxt, rv.get("resolved_ips", [])))
                current = nxt
                continue
            if resp.status_code >= 400:
                return {"ok": False, "stage": "http",
                        "reason": f"http_{resp.status_code}",
                        "status_code": resp.status_code,
                        "content_type": resp.headers.get("content-type", ""),
                        "requests_sent": 1, "final_url": current,
                        "resolved_ips": verdict.get("resolved_ips", [])}
            return {"ok": True, "stage": "ok", "status_code": resp.status_code,
                    "content_type": resp.headers.get("content-type", ""),
                    "text": _response_text(resp), "final_url": current, "requests_sent": 1,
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
                "status_code": fetched.get("status_code"),
                "final_url": fetched.get("final_url"),
                "requests_sent": fetched.get("requests_sent", 0),
            }
        else:
            raw_text = fetched["text"]
            content_type = fetched.get("content_type", "") or ""
            parsed_json = JSON_MISSING
            if "json" in content_type.lower() or raw_text.lstrip()[:1] in ("{", "["):
                parsed_json = try_parse_json_text(raw_text)
            if parsed_json is not JSON_MISSING and isinstance(parsed_json, (dict, list)):
                analysis = analyze_json_payload(parsed_json)
            else:
                analysis = analyze_html(raw_text, base_url=fetched["final_url"])
            result = {
                "schema": PROBE_SCHEMA, "ok": True, "stage": "ok",
                "url": url, "final_url": fetched["final_url"],
                "status_code": fetched["status_code"],
                "content_type": content_type,
                "bytes": len(raw_text.encode("utf-8", "ignore")),
                "robots_allowed": fetched.get("robots_allowed"),
                "resolved_ips": fetched.get("resolved_ips", []),
                "requests_sent": fetched.get("requests_sent", 1),
                **analysis,
            }
            result["needs_fields"] = not (
                result.get("suggested_collection") or result["suggested_extraction_spec"])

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