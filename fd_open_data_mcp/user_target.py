"""User-target fetch + declarative extraction (self-serve-crawl-intake B 档原语).

B 档的核心执行原语：给一个 target_spec（URL）+ extraction_spec（字段↔选择器），
过目标安全闸 → 逐跳复核定重定向 → 抓取 → 按选择器抽字段，产出可投递的行。

支持两种形态：
* 单行（无 ``item_selector``）：每个字段在整页取第一个匹配，返回一行；兼容
  既有 ``crawl_request(target_url=...)`` 自动规格。
* 多行（``item_selector`` 给出重复条目容器，如 ``table.quotes tr`` /
  ``div.card``）：对每个容器抽一行，字段选择器在容器内查找；表格列可直接用
  ``{"name": "...", "col": 0}``，条目自身文本用 ``{"name": "...", "self": true}``。
  结果行数上限由 ``target_spec.max_rows`` 控制（默认 200，最大 1000）。

设计取舍
--------
* 抽选用**最小 CSS 子集**（tag / .class / #id / 后代（空格）/ [attr=val] /
  :nth-of-type(n) / :nth-child(n)），只为把契约跑通与可测；生产执行面可用
  fd-industry-data 的 scrapling 做完整抽选，本模块的 ``extract_fields`` /
  ``extract_rows`` 是可替换的抽取器。不在这里手搓完整 CSS 引擎。
* 连接用 ``check_target`` 校验过的 IP：``_PinnedBackend`` 在 TCP connect 时把
  目标 host 换成 ``resolved_ips`` 里的 IP（URL 不变，故 Host/SNI/TLS 校验仍按
  原域名），杜绝「校验时公网、连接时重解析到私网」的 DNS 重绑定。经代理的请求
  由 forwarder 自己解析，客户端无从钉 IP。
* httpx 可用（仓库已有），不新增依赖。

ponytail: 新逻辑带测试 ``tests/test_user_target.py``（MockTransport，不出网）。
"""
from __future__ import annotations

import html.parser
import json
import re
import urllib.parse
from typing import Optional

from fd_open_data_mcp.json_source import (
    JSON_MISSING, extract_json_rows, field_has_json_path,
    find_json_next_url, is_json_selector, parse_json_path, spec_uses_json,
)
from fd_open_data_mcp.target_safety import (
    check_target, check_redirect, robots_allows,
)

_MAX_REDIRECTS = 5
_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
})
_NTH_RE = re.compile(r":(nth-of-type|nth-child)\((\d+)\)\s*$")
_URL_ATTRS = frozenset({
    "href", "src", "action", "poster", "data-src",
    "data-original", "data-lazy-src", "data-url", "srcset", "data-srcset",
})
_META_CHARSET_RE = re.compile(
    rb"<meta\b[^>]*?\bcharset\s*=\s*[\"\']?\s*([A-Za-z0-9_.:-]+)", re.I)
_HEADER_CHARSET_RE = re.compile(
    r"charset\s*=\s*[\"\']?\s*([A-Za-z0-9_.:-]+)", re.I)
_LATIN_CHARSETS = frozenset({"iso-8859-1", "latin-1", "latin1", "us-ascii"})


def _normalize_encoding(name: str | None) -> str | None:
    if not name:
        return None
    enc = name.strip().strip("\"'").lower()
    if enc in ("gb2312", "gbk", "gb_2312-80", "x-gbk", "csgb2312", "gb18030"):
        return "gb18030"
    return enc or None


def _response_text(resp) -> str:
    """取响应文本；兼容只给 HTTP 头或只靠 <meta charset> 声明编码的站点。

    httpx 在响应未声明 charset 时默认按 UTF-8 解码；国内不少老站点页面是
    GBK/GB2312 且只在 HTML ``<meta charset>`` 里声明，直接 resp.text 会乱码。
    这里优先响应头 charset（Latin-1 这类通用默认值除外），其次 HTML meta
    charset，再回退 UTF-8 / resp.text。
    """
    content = getattr(resp, "content", None)
    if not isinstance(content, (bytes, bytearray)) or not content:
        return resp.text
    header_charset = None
    try:
        header_charset = resp.charset_encoding
    except Exception:  # noqa: BLE001 — 非 httpx 响应对象兼容
        header_charset = None
    if not header_charset:
        try:
            ct = resp.headers.get("content-type", "") or ""
        except Exception:  # noqa: BLE001
            ct = ""
        m = _HEADER_CHARSET_RE.search(ct)
        if m:
            header_charset = m.group(1)
    meta_charset = None
    head_bytes = bytes(content[:4096])
    m = _META_CHARSET_RE.search(head_bytes)
    if m:
        meta_charset = m.group(1).decode("ascii", "ignore")
    header_norm = _normalize_encoding(header_charset)
    meta_norm = _normalize_encoding(meta_charset)
    candidates: list[str] = []
    if header_norm and header_norm not in _LATIN_CHARSETS:
        candidates.append(header_norm)
    if meta_norm:
        candidates.append(meta_norm)
    if header_norm and header_norm in _LATIN_CHARSETS:
        candidates.append(header_norm)
    if not candidates:
        candidates.append("utf-8")
    for enc in candidates:
        if enc == "utf-8" and bytes(content).startswith(b"\xef\xbb\xbf"):
            enc = "utf-8-sig"
        try:
            return bytes(content).decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return resp.text


def _effective_base_url(elements: list["_Element"], base_url: str | None) -> str | None:
    """页面有 ``<base href=...>`` 时，以它（按页面 URL 解析后）作为相对地址基准。"""
    for el in elements:
        if el.tag == "base":
            href = (el.attrs.get("href") or "").strip()
            if href:
                if base_url:
                    return urllib.parse.urljoin(base_url, href)
                return href
    return base_url


# ── extraction spec 结构校验（复用「先证可用」纪律的结构面）───────────────────
def validate_extraction_spec(spec) -> None:
    """抽取规格必须非空、每字段有 name 与 selector/const/col/self。

    这是结构门；「会在真实数据上抽到非空且可区分」由执行面的 golden 样本门把关。
    """
    if not spec:
        raise ValueError("extraction_spec is empty")
    seen = set()
    for f in spec:
        if not isinstance(f, dict):
            raise ValueError("each extraction field must be an object")
        name = f.get("name")
        if not name:
            raise ValueError("extraction field missing 'name'")
        if name in seen:
            raise ValueError(f"duplicate extraction field {name!r}")
        seen.add(name)
        has_selector = isinstance(f.get("selector"), str) and f["selector"].strip()
        has_const = "const" in f
        has_col = f.get("col") is not None
        has_self = bool(f.get("self"))
        has_json = field_has_json_path(f)
        if "json_path" in f and not has_json:
            raise ValueError(f"field {name!r} json_path must be a non-empty string")
        if not (has_selector or has_const or has_col or has_self or has_json):
            raise ValueError(
                f"field {name!r} has neither selector, const, col, self nor json_path")
        if has_col:
            col = f.get("col")
            if not isinstance(col, int) or isinstance(col, bool) or col < 0:
                raise ValueError(f"field {name!r} col must be a non-negative integer")
        if f.get("attr") is not None and not (
                isinstance(f.get("attr"), str) and f["attr"].strip()):
            raise ValueError(f"field {name!r} attr must be a non-empty string")
        if has_selector:
            _parse_selector_chain(f["selector"])
        if has_json:
            parse_json_path(f["json_path"])


def validate_item_selector(selector: str) -> None:
    """多行抽取的条目容器选择器：CSS 选择器或 $ 开头的 JSON 路径。"""
    if not isinstance(selector, str) or not selector.strip():
        raise ValueError("item_selector must be a non-empty selector")
    if is_json_selector(selector):
        parse_json_path(selector)
        return
    _parse_selector_chain(selector)


def validate_next_selector(selector: str) -> None:
    """翻页「下一页」选择器：CSS 选择器或 $ 开头的 JSON 路径。"""
    if not isinstance(selector, str) or not selector.strip():
        raise ValueError("next_selector must be a non-empty selector")
    if is_json_selector(selector):
        parse_json_path(selector)
        return
    _parse_selector_chain(selector)


# ── 最小选择器引擎 ───────────────────────────────────────────────────────────
class _Element:
    __slots__ = ("tag", "attrs", "classes", "id", "text", "parent", "children")

    def __init__(self, tag, attrs, parent=None):
        self.tag = tag
        self.attrs = attrs
        self.classes = set((attrs.get("class") or "").split())
        self.id = attrs.get("id")
        self.text = []
        self.parent = parent
        self.children: list["_Element"] = []


def _parse_selector(sel: str):
    """解析单个复合选择器：tag / #id / .class... / [attr=val] / :nth-*(n)。"""
    raw = (sel or "").strip()
    if not raw:
        raise ValueError("empty selector part")
    pseudo_kind = None
    pseudo_n = None
    m = _NTH_RE.search(raw)
    if m:
        pseudo_kind, pseudo_n = m.group(1), int(m.group(2))
        raw = raw[:m.start()]
    attr = None
    if "[" in raw and raw.endswith("]"):
        tag, rest = raw.split("[", 1)
        inner = rest[:-1]
        if "=" in inner:
            n, v = inner.split("=", 1)
            attr = (n.strip(), v.strip().strip("'\""))
        else:
            attr = (inner.strip(), None)
    else:
        tag = raw
    el_id = None
    if "#" in tag:
        tag, el_id = tag.split("#", 1)
    classes = set()
    if "." in tag:
        parts = tag.split(".")
        tag, classes = parts[0], set(parts[1:])
    if not tag and not el_id and not classes and not attr and not pseudo_kind:
        raise ValueError(f"invalid selector part: {sel!r}")
    return {"tag": tag or None, "id": el_id, "classes": classes,
            "attr": attr, "pseudo_kind": pseudo_kind, "pseudo_n": pseudo_n}


def _parse_selector_chain(sel: str) -> list[dict]:
    """空格分隔的后代选择器链（如 ``table.quotes tr``）。"""
    if not isinstance(sel, str) or not sel.strip():
        raise ValueError("selector must be a non-empty string")
    return [_parse_selector(part) for part in sel.split()]


def _sibling_elements(el: _Element) -> list[_Element]:
    if el.parent is not None:
        return el.parent.children
    return [el]


def _pseudo_index(el: _Element, kind: str) -> int:
    siblings = _sibling_elements(el)
    if kind == "nth-child":
        return next((i for i, x in enumerate(siblings, 1) if x is el), 1)
    same = [x for x in siblings if x.tag == el.tag]
    return next((i for i, x in enumerate(same, 1) if x is el), 1)


def _matches(el: _Element, q) -> bool:
    if q["tag"] and el.tag != q["tag"]:
        return False
    if q["id"] and el.id != q["id"]:
        return False
    if q["classes"] and not q["classes"].issubset(el.classes):
        return False
    if q["attr"]:
        name, val = q["attr"]
        if name not in el.attrs:
            return False
        if val is not None and el.attrs.get(name) != val:
            return False
    if q.get("pseudo_kind"):
        if _pseudo_index(el, q["pseudo_kind"]) != q["pseudo_n"]:
            return False
    return True


class _Collector(html.parser.HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack: list[_Element] = []
        self.elements: list[_Element] = []

    def _add(self, tag, attrs, *, push: bool):
        parent = self.stack[-1] if self.stack else None
        el = _Element(tag, dict(attrs), parent=parent)
        if parent is not None:
            parent.children.append(el)
        self.elements.append(el)
        if push and tag not in _VOID_TAGS:
            self.stack.append(el)
        return el

    def handle_starttag(self, tag, attrs):
        self._add(tag, attrs, push=True)

    def handle_startendtag(self, tag, attrs):
        self._add(tag, attrs, push=False)

    def handle_data(self, data):
        # 追加到栈上每个元素，使祖先元素的文本包含子孙文本（简化 DOM 文本聚合）。
        for el in self.stack:
            el.text.append(data)

    def handle_endtag(self, tag):
        if tag in _VOID_TAGS:
            return
        if self.stack and self.stack[-1].tag == tag:
            self.stack.pop()
        else:
            for i in range(len(self.stack) - 1, -1, -1):
                if self.stack[i].tag == tag:
                    del self.stack[i:]
                    break


def _all_text(el: _Element) -> str:
    return " ".join(t.strip() for t in el.text if t.strip())


def _descendants(el: _Element):
    for child in el.children:
        yield child
        yield from _descendants(child)


def _descendants_inclusive(el: _Element):
    yield el
    yield from _descendants(el)


def _select_document(elements: list[_Element], chain: list[dict]) -> list[_Element]:
    matches = [el for el in elements if _matches(el, chain[0])]
    for q in chain[1:]:
        seen = set()
        nxt = []
        for m in matches:
            for el in _descendants(m):
                if id(el) in seen:
                    continue
                if _matches(el, q):
                    seen.add(id(el))
                    nxt.append(el)
        matches = nxt
        if not matches:
            break
    return matches


def _select_within(item: _Element, chain: list[dict]) -> list[_Element]:
    matches = [el for el in _descendants_inclusive(item) if _matches(el, chain[0])]
    for q in chain[1:]:
        seen = set()
        nxt = []
        for m in matches:
            for el in _descendants(m):
                if id(el) in seen:
                    continue
                if _matches(el, q):
                    seen.add(id(el))
                    nxt.append(el)
        matches = nxt
        if not matches:
            break
    return matches


def _cell_elements(row: _Element) -> list[_Element]:
    return [c for c in row.children if c.tag in ("td", "th")]


def _span_int(raw, default: int = 1) -> int:
    try:
        n = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return max(1, min(n, 50))


def _expanded_cells_by_row(elements: list[_Element]) -> dict[int, list[_Element]]:
    """按表格展开 rowspan/colspan，返回 id(tr) -> 展开后的单元格元素列表。"""
    cache: dict[int, list[_Element]] = {}
    for table_el in elements:
        if table_el.tag != "table":
            continue
        trs = []
        for d in _descendants(table_el):
            if d.tag != "tr":
                continue
            p = d.parent
            while p is not None and p.tag != "table":
                p = p.parent
            if p is table_el:
                trs.append(d)
        if not trs:
            continue
        pending: dict[int, dict] = {}
        for tr in trs:
            raw_cells = _cell_elements(tr)
            expanded: list[_Element] = []
            col = 0

            def _flush(c: int) -> int:
                while c in pending:
                    entry = pending[c]
                    expanded.append(entry["cell"])
                    entry["left"] -= 1
                    if entry["left"] <= 0:
                        del pending[c]
                    c += 1
                return c

            for cell in raw_cells:
                col = _flush(col)
                colspan = _span_int(cell.attrs.get("colspan"))
                rowspan = _span_int(cell.attrs.get("rowspan"))
                for j in range(colspan):
                    idx = col + j
                    expanded.append(cell)
                    if rowspan > 1:
                        pending[idx] = {"cell": cell, "left": rowspan - 1}
                col += colspan
            _flush(col)
            for c in sorted(k for k in list(pending) if k >= col):
                while len(expanded) < c:
                    expanded.append(_Element("td", {}))
                if c not in pending:
                    continue
                entry = pending[c]
                expanded.append(entry["cell"])
                entry["left"] -= 1
                if entry["left"] <= 0:
                    del pending[c]
            cache[id(tr)] = expanded
    return cache


def _first_tr(el: _Element | None) -> _Element | None:
    if el is None:
        return None
    if el.tag == "tr":
        return el
    return next((d for d in _descendants(el) if d.tag == "tr"), None)


def _has_ancestor_tag(el: _Element | None, tag: str) -> bool:
    p = el.parent if el is not None else None
    while p is not None:
        if p.tag == tag:
            return True
        p = p.parent
    return False


def _first_srcset_url(value: str) -> str:
    """srcset 可能含多项（``a.jpg 1x, b.jpg 2x``），取第一项 URL。"""
    first = (value or "").split(",", 1)[0].strip()
    return first.split()[0] if first else ""


def _maybe_resolve_url(value, attr, base_url: Optional[str]):
    """把 href/src/srcset 等 URL 属性里的相对地址按当前页 URL 绝对化。"""
    if not isinstance(value, str):
        return value
    attr_l = (attr or "").lower()
    if attr_l not in _URL_ATTRS:
        return value
    raw = value.strip()
    if attr_l in ("srcset", "data-srcset"):
        raw = _first_srcset_url(raw)
        if not base_url:
            return raw
    if not base_url:
        return value
    if not raw or raw.startswith(("#",)) or raw.lower().startswith(
            ("javascript:", "mailto:", "tel:", "data:")):
        return value
    return urllib.parse.urljoin(base_url, raw)


def _field_value(item: Optional[_Element], f: dict,
                 col_elements: list[_Element],
                 base_url: Optional[str] = None,
                 row_cells: list[_Element] | None = None) -> object:
    if "const" in f:
        return f.get("const")
    if f.get("self"):
        el = item
        if el is None:
            return None
        if f.get("attr"):
            return _maybe_resolve_url(el.attrs.get(f["attr"]), f.get("attr"), base_url)
        return _all_text(el)
    if f.get("col") is not None:
        if item is None:
            return None
        row = item if item.tag == "tr" else next(
            (el for el in _descendants(item) if el.tag == "tr"), None)
        if row is None:
            return None
        cells = row_cells if row_cells is not None else _cell_elements(row)
        idx = int(f["col"])
        if idx < 0 or idx >= len(cells):
            return None
        cell = cells[idx]
        if f.get("attr"):
            attr = f["attr"]
            raw = cell.attrs.get(attr)
            if raw is None:
                # 表格列里的链接/图片通常在 td 内子元素上：取格内第一个带该属性的后代，
                # 例如 col=0 + attr=href 抽第一列 <a href>，col=1 + attr=src 抽缩略图。
                hit = next((d for d in _descendants(cell)
                            if d.attrs.get(attr) is not None), None)
                raw = hit.attrs.get(attr) if hit is not None else None
            return _maybe_resolve_url(raw, attr, base_url)
        return _all_text(cell)
    chain = _parse_selector_chain(f["selector"])
    hits = (_select_document(col_elements, chain) if item is None
            else _select_within(item, chain))
    if not hits:
        return None
    hit = hits[0]
    if f.get("attr"):
        return _maybe_resolve_url(hit.attrs.get(f["attr"]), f.get("attr"), base_url)
    return _all_text(hit)


def extract_fields(html: str, spec, *, base_url: Optional[str] = None) -> dict:
    """按 extraction_spec 抽字段，返回 {name: value}（整页单行，兼容旧契约）。"""
    validate_extraction_spec(spec)
    col = _Collector()
    col.feed(html or "")
    base_url = _effective_base_url(col.elements, base_url)
    cells_cache = {}
    first_row_cells = None
    if any(f.get("col") is not None for f in spec):
        cells_cache = _expanded_cells_by_row(col.elements)
        tr = next((el for el in col.elements
                   if el.tag == "tr" and any(c.tag == "td" for c in _cell_elements(el))),
                  None)
        if tr is not None:
            first_row_cells = cells_cache.get(id(tr))
    out = {}
    for f in spec:
        out[f["name"]] = _field_value(
            None, f, col.elements, base_url=base_url,
            row_cells=first_row_cells if f.get("col") is not None else None)
    return out


def extract_rows(html: str, spec, *, item_selector: str | None = None,
                 max_rows: int = 200, base_url: Optional[str] = None) -> list[dict]:
    """按 extraction_spec 抽取行：多行列表（item_selector）或整页单行。

    多行模式会跳过表头行（整行都是 ``<th>`` 的 ``tr``）与所有字段都为空的
    条目；结果最多 ``max_rows`` 行（clamp 1..1000）。单行模式保持旧行为：
    永远返回一行。
    """
    validate_extraction_spec(spec)
    limit = max(1, min(int(max_rows or 200), 1000))
    col = _Collector()
    col.feed(html or "")
    base_url = _effective_base_url(col.elements, base_url)
    if not item_selector:
        if any(f.get("col") is not None for f in spec):
            cells_cache = _expanded_cells_by_row(col.elements)
            row = next((el for el in col.elements
                        if el.tag == "tr" and any(c.tag == "td" for c in _cell_elements(el))),
                       None)
            row_cells = cells_cache.get(id(row)) if row is not None else None
            return [{f["name"]: _field_value(
                row, f, col.elements, base_url=base_url,
                row_cells=row_cells if f.get("col") is not None else None)
                for f in spec}]
        return [{f["name"]: _field_value(None, f, col.elements, base_url=base_url)
                 for f in spec}]

    validate_item_selector(item_selector)
    chain = _parse_selector_chain(item_selector)
    items = _select_document(col.elements, chain)
    cells_cache = (_expanded_cells_by_row(col.elements)
                   if any(f.get("col") is not None for f in spec) else {})
    rows: list[dict] = []
    for item in items:
        if item.tag == "tr":
            cells = _cell_elements(item)
            if (cells and all(c.tag == "th" for c in cells)) or _has_ancestor_tag(item, "thead"):
                continue  # 表头行不作为数据
        row_cells = None
        if cells_cache:
            tr = _first_tr(item)
            if tr is not None:
                row_cells = cells_cache.get(id(tr))
        row = {f["name"]: _field_value(
            item, f, col.elements, base_url=base_url,
            row_cells=row_cells if f.get("col") is not None else None)
            for f in spec}
        if not any(v not in (None, "") for v in row.values()):
            continue
        rows.append(row)
        if len(rows) >= limit:
            break
    return rows


_NEXT_HREF_ATTRS = ("href", "data-href", "data-url", "data-next",
                    "data-next-url", "data-page-url", "data-pageurl", "data-link")
_PAGE_QUERY_KEYS = {
    "page", "p", "pageno", "pagenum", "pageindex", "pn", "pg",
    "curpage", "currentpage", "page_no", "page_num", "page_index",
}


def _clean_next_value(raw) -> str | None:
    value = (raw or "").strip()
    if not value or value.startswith("#") or value.lower().startswith(
            ("javascript:", "mailto:", "tel:")):
        return None
    if value.lower() in {"true", "false", "1", "0", "null", "none"}:
        return None
    return value


def _next_attr_value(el: _Element) -> str | None:
    for attr in _NEXT_HREF_ATTRS:
        value = _clean_next_value(el.attrs.get(attr))
        if value:
            return value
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


def _select_option_raw(opt: _Element) -> str:
    raw = (opt.attrs.get("value") or "").strip()
    return raw if raw else _all_text(opt).strip()


def _resolve_select_value(select_el: _Element, value: str,
                          base_url: str | None) -> str | None:
    raw = (value or "").strip()
    if not raw or raw.startswith("#") or raw.lower().startswith(
            ("javascript:", "mailto:", "tel:")):
        return None
    template = (select_el.attrs.get("data-url-template")
                or select_el.attrs.get("data-href-template")
                or "").strip()
    if template and ("{value}" in template or "%s" in template):
        if "{value}" in template:
            target = template.replace("{value}", raw)
        else:
            try:
                target = template % raw
            except (TypeError, ValueError):
                target = template
        return urllib.parse.urljoin(base_url or "", target)
    if raw.startswith(("http://", "https://", "//", "/", "./", "../", "?")) or (
            "=" in raw or ".html" in raw or ".htm" in raw):
        return urllib.parse.urljoin(base_url or "", raw)
    if raw.isdigit():
        name = (select_el.attrs.get("name") or "page").strip() or "page"
        if base_url:
            parsed = urllib.parse.urlsplit(base_url)
            new_path = re.sub(r"(/page/)\d+(?=/|$)", rf"\g<1>{raw}", parsed.path)
            if new_path != parsed.path:
                return urllib.parse.urlunsplit((
                    parsed.scheme, parsed.netloc, new_path, parsed.query,
                    parsed.fragment))
            query = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
            query[name] = raw
            return urllib.parse.urlunsplit((
                parsed.scheme, parsed.netloc, parsed.path,
                urllib.parse.urlencode(query), parsed.fragment))
        return f"?{name}={raw}"
    return urllib.parse.urljoin(base_url or "", raw)


def _active_page_number(container: _Element) -> int | None:
    current_classes = {"active", "current", "selected", "is-active", "is-current",
                       "on", "cur"}
    for el in _descendants_inclusive(container):
        classes = {c.lower() for c in el.classes}
        aria = (el.attrs.get("aria-current") or "").lower()
        if not (aria in ("page", "true") or bool(classes & current_classes)):
            continue
        text = _all_text(el).strip()
        if re.fullmatch(r"\d{1,5}", text):
            return int(text)
    return None


def _find_numbered_next_in_container(container: _Element, base_url: str) -> str | None:
    """分页容器内有多个页码链接时，按当前页（URL 或 active 标记）选下一个更大页码。"""
    candidates: list[tuple[int, str]] = []
    for el in _descendants(container):
        if el.tag not in ("a", "button"):
            continue
        if el.attrs.get("disabled") is not None or (
                el.attrs.get("aria-disabled") or "").lower() == "true":
            continue
        if any(c.lower() in ("disabled", "is-disabled") for c in el.classes):
            continue
        value = _next_attr_value(el)
        if not value:
            continue
        text = _all_text(el).strip()
        page_num = int(text) if re.fullmatch(r"\d{1,5}", text) else None
        if page_num is None:
            abs_url = urllib.parse.urljoin(base_url, value)
            page_num = _page_num_from_url(abs_url)
        if page_num is None or page_num < 1:
            continue
        candidates.append((page_num, urllib.parse.urljoin(base_url, value)))
    if not candidates:
        return None
    current = _page_num_from_url(base_url)
    if current is None:
        current = _active_page_number(container)
    if current is None:
        current = 1
    greater = [item for item in candidates if item[0] > current]
    if not greater:
        return None
    greater.sort(key=lambda item: item[0])
    return greater[0][1]


def _select_next_url(select_el: _Element, base_url: str) -> str | None:
    options = [d for d in _descendants(select_el) if d.tag == "option"]
    if len(options) < 2:
        return None
    resolved = []
    for opt in options:
        raw = _select_option_raw(opt)
        if "disabled" in opt.attrs:
            resolved.append(None)
            continue
        resolved.append(_resolve_select_value(select_el, raw, base_url))
    current_idx = next(
        (i for i, opt in enumerate(options) if "selected" in opt.attrs), None)
    if current_idx is None:
        base_key = (base_url or "").split("#", 1)[0]
        for i, url in enumerate(resolved):
            if url and url.split("#", 1)[0] == base_key:
                current_idx = i
                break
    if current_idx is None:
        base_num = _page_num_from_url(base_url)
        if base_num is not None:
            for i, url in enumerate(resolved):
                if url and _page_num_from_url(url) == base_num:
                    current_idx = i
                    break
    if current_idx is not None:
        for url in resolved[current_idx + 1:]:
            if url and url.split("#", 1)[0] != (base_url or "").split("#", 1)[0]:
                return url
        return None
    base_num = _page_num_from_url(base_url)
    if base_num is None and base_url:
        base_num = 1
    if base_num is not None:
        candidates = []
        for url in resolved:
            if not url:
                continue
            num = _page_num_from_url(url)
            if num is not None and num > base_num:
                candidates.append((num, url))
        if candidates:
            return min(candidates, key=lambda x: x[0])[1]
    for url in resolved:
        if url and url.split("#", 1)[0] != (base_url or "").split("#", 1)[0]:
            return url
    return None


def find_next_url(html: str, next_selector: str, base_url: str) -> str | None:
    """按选择器找「下一页」链接/控件并解析为绝对 URL；找不到返回 None。

    支持 a/button/元素的 href 与 data-href/data-url/data-next/data-next-url，
    以及 ``<select>`` 页码下拉（选中项/当前 URL 后的下一项）。跳过空值、锚点、
    javascript: 与禁用控件。
    """
    validate_next_selector(next_selector)
    if is_json_selector(next_selector):
        return None
    col = _Collector()
    col.feed(html or "")
    base_url = _effective_base_url(col.elements, base_url)
    chain = _parse_selector_chain(next_selector)
    for el in _select_document(col.elements, chain):
        if el.tag == "select":
            target = _select_next_url(el, base_url)
            if target:
                return target
            continue
        if el.attrs.get("disabled") is not None or (
                el.attrs.get("aria-disabled") or "").lower() == "true":
            continue
        if any(c.lower() in ("disabled", "is-disabled") for c in el.classes):
            continue
        value = _next_attr_value(el)
        if value:
            return urllib.parse.urljoin(base_url, value)
        target = _find_numbered_next_in_container(el, base_url)
        if target:
            return target
    return None


# ── 抓取 + 逐跳复核定重定向 ─────────────────────────────────────────────────
class _PinnedBackend:
    """httpcore 网络后端：TCP connect 时把校验过的 host 换成定死的 IP。

    只换 connect 目标，URL/Host/SNI 仍是原域名（httpcore 用 origin host 建 TLS
    SNI），所以证书校验、Host 头、代理路径都不变。
    """

    def __init__(self, pins: dict[str, str]):
        from httpcore._backends.sync import SyncBackend
        self._inner = SyncBackend()
        self.pins = pins

    def connect_tcp(self, host, port, timeout=None, local_address=None,
                    socket_options=None):
        return self._inner.connect_tcp(
            self.pins.get(host, host), port, timeout=timeout,
            local_address=local_address, socket_options=socket_options)

    def connect_unix_socket(self, *args, **kwargs):
        return self._inner.connect_unix_socket(*args, **kwargs)

    def sleep(self, seconds):
        self._inner.sleep(seconds)


def _pins_for(url: str, resolved_ips) -> dict[str, str]:
    host = urllib.parse.urlsplit(url).hostname
    if not host or not resolved_ips:
        return {}
    # 优先 IPv4，避免无 IPv6 网络把首跳连挂。
    ipv4 = [ip for ip in resolved_ips if ":" not in ip]
    return {host: (ipv4 or resolved_ips)[0]}


def _load_json_root(page_text: str, script_selector: str | None = None):
    """解析 JSON 根：script_selector 存在时先从 HTML 中定位并解析脚本 JSON。"""
    if script_selector:
        if not isinstance(script_selector, str) or not script_selector.strip():
            return JSON_MISSING
        col = _Collector()
        try:
            col.feed(page_text or "")
        except Exception:  # noqa: BLE001 — 坏 HTML 解析失败按无 JSON 处理
            return JSON_MISSING
        try:
            chain = _parse_selector_chain(script_selector)
        except ValueError:
            return JSON_MISSING
        for hit in _select_document(col.elements, chain):
            raw = "".join(hit.text).strip()
            if not raw:
                continue
            try:
                return json.loads(raw)
            except Exception:  # noqa: BLE001 — 尝试下一个匹配脚本
                continue
        return JSON_MISSING
    raw = (page_text or "").lstrip("\ufeff \t\r\n")
    if not raw:
        return JSON_MISSING
    try:
        return json.loads(raw)
    except Exception:  # noqa: BLE001 — 不是 JSON 正文
        return JSON_MISSING


def _row_signature(row: dict) -> str:
    payload = {k: v for k, v in row.items() if not str(k).startswith("_")}
    try:
        return json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:  # noqa: BLE001 — 非标准值退回字符串表示
        return str(sorted((str(k), str(v)) for k, v in payload.items()))


def fetch_and_extract(target_spec: dict, extraction_spec,
                      *, client=None, proxy_client=None,
                      owner_kind=None, owner_id=None,
                      respect_robots: bool = True) -> dict:
    """抓一个用户目标并按规格抽取。返回 ``{"ok", "rows"|"reason", "url"}``。

    ``target_spec.item_selector`` 存在时按多行列表抽取，``target_spec.max_rows``
    控制上限（默认 200）；否则保持单行行为。
    ``target_spec.next_selector`` 存在时按「下一页」链接自动翻页（最多
    ``target_spec.max_pages``，默认 5、上限 20），合并各页行直到 ``max_rows``；
    每页都重新过安全闸、robots 与逐跳重定向复核，并标记 ``_page``。
    ``client`` 是 httpx.Client（测试注入 MockTransport）；``proxy_client`` 给出时
    按 (owner,target) 取出口并注入 httpx。
    """
    import httpx

    url = (target_spec or {}).get("url_template")
    if not url:
        return {"ok": False, "reason": "no_url", "url": url}
    verdict = check_target(url)
    if not verdict["ok"]:
        return {"ok": False, "reason": verdict["reason"], "url": url}

    next_selector = (target_spec or {}).get("next_selector")
    if next_selector:
        try:
            validate_next_selector(next_selector)
        except ValueError:
            return {"ok": False, "reason": "invalid_next_selector", "url": url}
    is_json = spec_uses_json(extraction_spec)
    json_script_selector = (target_spec or {}).get("json_script_selector")
    item_selector_check = (target_spec or {}).get("item_selector")
    if item_selector_check:
        if is_json and not is_json_selector(item_selector_check):
            return {"ok": False, "reason": "invalid_item_selector", "url": url}
        if not is_json and is_json_selector(item_selector_check):
            return {"ok": False, "reason": "invalid_item_selector", "url": url}
    try:
        max_pages = max(1, min(int((target_spec or {}).get("max_pages") or 5), 20))
    except (TypeError, ValueError):
        max_pages = 5
    try:
        limit = max(1, min(int((target_spec or {}).get("max_rows") or 200), 1000))
    except (TypeError, ValueError):
        limit = 200

    own_client = client is None
    pins = _pins_for(url, verdict["resolved_ips"])
    lease = None
    if own_client:
        proxy_url = None
        if proxy_client is not None and owner_kind is not None:
            from fd_open_data_mcp.proxy.egress import (
                acquire_for_owner, egress_source_key,
            )
            host = urllib.parse.urlparse(url).hostname or ""
            source_key = egress_source_key(owner_kind, owner_id, host)
            lease = (source_key, acquire_for_owner(
                proxy_client, owner_kind, owner_id, host))
            proxy_url = getattr(lease[1], "upstream_url", None)
        if proxy_url:
            client = httpx.Client(proxy=proxy_url, follow_redirects=False,
                                  timeout=30.0)
        else:
            import httpcore
            transport = httpx.HTTPTransport()
            # httpx 0.28 不暴露 network_backend 注入口，只能换内部 pool。
            transport._pool = httpcore.ConnectionPool(
                network_backend=_PinnedBackend(pins))
            client = httpx.Client(transport=transport, follow_redirects=False,
                                  timeout=30.0)
    # 未判定即视为传输失败：异常/超时会把电路记成 transient；目标/策略拒绝
    # 记 blocked（出口无过）；成功记 ok。finally 必然 release，D4 熔断才看得见。
    outcome = "transient"
    robots_cache: dict[str, str | None] = {}
    try:
        item_selector = (target_spec or {}).get("item_selector")
        rows: list[dict] = []
        pages_fetched = 0
        partial_reason = None
        seen_pages: set[str] = set()
        seen_signatures: set[str] = set()
        deduped_rows = 0
        current = url
        first_failure: dict | None = None
        while pages_fetched < max_pages:
            page_url = current
            if page_url in seen_pages:
                break
            seen_pages.add(page_url)
            if pages_fetched > 0:
                pv = check_target(page_url)
                if not pv["ok"]:
                    partial_reason = pv["reason"]
                    break
                pins.update(_pins_for(page_url, pv.get("resolved_ips", [])))
            if respect_robots:
                p = urllib.parse.urlparse(page_url)
                origin = f"{p.scheme}://{p.netloc}"
                if origin not in robots_cache:
                    try:
                        rb = client.get(f"{origin}/robots.txt")
                        robots_cache[origin] = rb.text if rb.status_code == 200 else None
                    except Exception:  # robots 拿不到按放行处理（保守不阻断合法目标）
                        robots_cache[origin] = None
                rules = robots_cache.get(origin)
                if rules is not None and not robots_allows(p.path or "/", rules):
                    if pages_fetched == 0:
                        outcome = "blocked"
                        return {"ok": False, "reason": "robots", "url": url}
                    partial_reason = "robots"
                    break
            resp = None
            redirect_error = None
            for _ in range(_MAX_REDIRECTS + 1):
                resp = client.get(page_url)
                if resp.is_redirect:
                    nxt = urllib.parse.urljoin(page_url, resp.headers["location"])
                    rv = check_redirect(page_url, nxt)
                    if not rv["ok"]:
                        redirect_error = rv
                        break
                    pins.update(_pins_for(nxt, rv.get("resolved_ips", [])))
                    page_url = nxt
                    continue
                break
            if redirect_error is not None:
                if pages_fetched == 0:
                    outcome = "blocked"
                    return {"ok": False, "reason": redirect_error["reason"], "url": page_url}
                partial_reason = redirect_error["reason"]
                break
            if resp is None:
                partial_reason = "too_many_redirects"
                break
            if resp.is_redirect:
                if pages_fetched == 0:
                    outcome = "blocked"
                    return {"ok": False, "reason": "too_many_redirects", "url": page_url}
                partial_reason = "too_many_redirects"
                break
            if resp.status_code >= 400:
                reason = f"http_{resp.status_code}"
                if pages_fetched == 0:
                    first_failure = {"ok": False, "reason": reason, "url": page_url}
                    break
                partial_reason = reason
                break
            page_html = _response_text(resp)
            remaining = limit - len(rows)
            parsed_root = JSON_MISSING
            if is_json:
                parsed_root = _load_json_root(page_html, json_script_selector)
                if parsed_root is JSON_MISSING:
                    if pages_fetched == 0:
                        return {"ok": False, "reason": "invalid_json", "url": page_url}
                    partial_reason = "invalid_json"
                    break
                page_rows = extract_json_rows(
                    parsed_root, extraction_spec,
                    item_selector=item_selector, max_rows=max(remaining, 1))
            else:
                page_rows = extract_rows(page_html, extraction_spec,
                                         item_selector=item_selector,
                                         max_rows=remaining, base_url=page_url)
            page_signatures: set[str] = set()
            kept_rows: list[dict] = []
            for row in page_rows:
                sig = _row_signature(row)
                if sig in seen_signatures:
                    deduped_rows += 1
                    continue
                kept_rows.append(row)
                page_signatures.add(sig)
            seen_signatures.update(page_signatures)
            page_rows = kept_rows
            if next_selector:
                for row in page_rows:
                    row["_page"] = pages_fetched + 1
            for row in page_rows:
                row["_url"] = page_url
            rows.extend(page_rows)
            pages_fetched += 1
            seen_pages.add(page_url)
            outcome = "ok"
            if len(rows) >= limit or not next_selector:
                break
            if is_json and is_json_selector(next_selector):
                next_url = find_json_next_url(parsed_root, next_selector, page_url)
            else:
                next_url = find_next_url(page_html, next_selector, page_url)
            if not next_url or next_url in seen_pages:
                break
            current = next_url
        if first_failure is not None and not rows:
            return first_failure
        result = {"ok": True, "rows": rows,
                  "url": page_url if pages_fetched <= 1 else url,
                  "deduped_rows": deduped_rows}
        if next_selector:
            result["pages"] = pages_fetched
            if partial_reason:
                result["partial_reason"] = partial_reason
        return result
    finally:
        if lease is not None:
            proxy_client.release(lease[0], lease[1].addr_id,
                                 lease[1].provider, outcome)
        if own_client:
            client.close()
