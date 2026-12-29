"""JSON / 嵌入式 JSON 来源的探测与抽取（云采集 JSON 支持）。

约定：
- ``item_selector`` / ``next_selector`` 以 ``$`` 开头时按 JSON 路径解释
  （如 ``$`` / ``$.data.items`` / ``$.next``）；
- 字段 spec 用 ``json_path`` 指向条目内的值（相对当前条目，同样以 ``$`` 开头）；
- 纯 JSON 响应直接解析正文；嵌入式 JSON 由 ``target_spec.json_script_selector``
  先定位 ``<script>`` 文本再解析。
"""
from __future__ import annotations

import json
import re
import urllib.parse
from typing import Any

JSON_MISSING = object()
_JSON_MISSING = JSON_MISSING
_NEXT_VALUE_KEYS = (
    "next", "next_url", "nextUrl", "nextLink", "next_page_url", "nextPageUrl",
    "next_page", "nextPage", "@odata.nextLink",
)
_NEXT_CONTAINER_KEYS = ("pagination", "paging", "meta", "links", "_links")
_LIST_HINT_KEYS = {
    "items", "item", "data", "records", "record", "rows", "row", "list",
    "results", "result", "entries", "products", "articles", "posts", "jobs",
    "nodes", "edges", "hits", "docs", "values", "goods", "list_items",
}
_PATH_TOKEN_RE = re.compile(r"[^.\[\]]+")


def _parse_json_path(path: str) -> list[str | int]:
    """解析简化 JSONPath：``$`` / ``$.data.items`` / ``$['a.b'][0]``。"""
    if not isinstance(path, str):
        raise ValueError("json_path must be a string")
    s = path.strip()
    if s in ("", "$", "$."):
        return []
    if s.startswith("$"):
        s = s[1:]
    elif s.startswith("."):
        s = s[1:]
    tokens: list[str | int] = []
    i, n = 0, len(s)
    while i < n:
        ch = s[i]
        if ch == ".":
            i += 1
            continue
        if ch == "[":
            end = s.find("]", i)
            if end == -1:
                raise ValueError(f"invalid json_path {path!r}: missing ']'")
            inner = s[i + 1:end].strip()
            if not inner:
                raise ValueError(f"invalid json_path {path!r}: empty brackets")
            if re.fullmatch(r"\d+", inner):
                tokens.append(int(inner))
            elif (len(inner) >= 2 and inner[0] == inner[-1]
                  and inner[0] in ("'", '"')):
                tokens.append(inner[1:-1])
            else:
                raise ValueError(f"invalid json_path {path!r}: bad index {inner!r}")
            i = end + 1
            continue
        j = i
        while j < n and s[j] not in ".[":
            j += 1
        key = s[i:j].strip()
        if not key:
            raise ValueError(f"invalid json_path {path!r}")
        tokens.append(key)
        i = j
    return tokens


def parse_json_path(path: str) -> list[str | int]:
    """公开路径解析（校验复用），见 :func:`_parse_json_path`。"""
    return _parse_json_path(path)


def format_json_path(tokens: list[str | int] | tuple[str | int, ...]) -> str:
    out = "$"
    for tok in tokens:
        if isinstance(tok, int):
            out += f"[{tok}]"
        elif re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", tok):
            out += f".{tok}"
        else:
            out += "[" + json.dumps(tok, ensure_ascii=False) + "]"
    return out


def is_json_selector(selector: Any) -> bool:
    """以 ``$`` 开头的选择器按 JSON 路径解释。"""
    return isinstance(selector, str) and selector.strip().startswith("$")


def field_has_json_path(field: Any) -> bool:
    return (isinstance(field, dict) and isinstance(field.get("json_path"), str)
            and bool(field["json_path"].strip()))


def spec_uses_json(spec: Any) -> bool:
    return any(field_has_json_path(f) for f in (spec or []))


def json_get(data: Any, path: str | list[str | int] | tuple[str | int, ...]):
    """按 JSON 路径取值；缺失返回 ``_JSON_MISSING`` 哨兵。"""
    tokens = parse_json_path(path) if isinstance(path, str) else list(path)
    cur = data
    for tok in tokens:
        if isinstance(tok, int):
            if not isinstance(cur, list) or tok < 0 or tok >= len(cur):
                return _JSON_MISSING
            cur = cur[tok]
        else:
            if not isinstance(cur, dict) or tok not in cur:
                return _JSON_MISSING
            cur = cur[tok]
    return cur


def _json_field_value(item: Any, field: dict):
    if "const" in field:
        return field.get("const")
    if field_has_json_path(field):
        tokens = _parse_json_path(field["json_path"])
        if not tokens:
            return item
        val = json_get(item, tokens)
        return None if val is _JSON_MISSING else val
    if field.get("self"):
        return item
    return None


def _json_nonempty(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, dict)):
        return bool(value)
    return True


def extract_json_fields(data: Any, spec: Any) -> dict:
    """单条 JSON 对象/值按 spec 抽字段。"""
    return {f["name"]: _json_field_value(data, f) for f in (spec or [])}


def extract_json_rows(data: Any, spec: Any, *, item_selector: str | None = None,
                      max_rows: int = 200) -> list[dict]:
    """按 spec 从 JSON 数据抽行：有 item_selector(JSON 路径) 抽列表，否则单行。"""
    limit = max(1, min(int(max_rows or 200), 1000))
    if not item_selector:
        return [extract_json_fields(data, spec)]
    tokens = _parse_json_path(item_selector)
    items = data if not tokens else json_get(data, tokens)
    if items is _JSON_MISSING:
        return []
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list):
        return []
    rows: list[dict] = []
    for item in items:
        row = extract_json_fields(item, spec)
        if not any(_json_nonempty(v) for v in row.values()):
            continue
        rows.append(row)
        if len(rows) >= limit:
            break
    return rows


def find_json_next_url(data: Any, next_selector: str,
                       base_url: str) -> str | None:
    """从 JSON 根对象按 next_selector（JSON 路径）取下一页 URL。"""
    if not is_json_selector(next_selector):
        return None
    try:
        tokens = _parse_json_path(next_selector)
    except ValueError:
        return None
    val = data if not tokens else json_get(data, tokens)
    if val is _JSON_MISSING or val is None:
        return None
    if isinstance(val, dict):
        val = val.get("href") or val.get("url") or val.get("next")
    if not isinstance(val, str):
        return None
    raw = val.strip()
    if not raw or raw.startswith("#") or raw.lower().startswith(
            ("javascript:", "mailto:", "tel:")):
        return None
    return urllib.parse.urljoin(base_url, raw)


def _scalar_paths(obj: Any, prefix: tuple[str | int, ...] = (),
                  depth: int = 0, max_depth: int = 2):
    if not isinstance(obj, dict):
        return
    for k, v in obj.items():
        if k is None:
            continue
        key = str(k)
        path = prefix + (key,)
        if isinstance(v, dict):
            if depth < max_depth:
                yield from _scalar_paths(v, path, depth + 1, max_depth)
        elif isinstance(v, list):
            continue
        else:
            yield path


def _infer_json_fields(items: list[Any]) -> list[dict]:
    sample = [it for it in items[:20] if isinstance(it, dict)]
    if not sample:
        return [{"name": "value", "json_path": "$"}]
    counts: dict[tuple, int] = {}
    order: list[tuple] = []
    for item in sample:
        for path in _scalar_paths(item):
            if path not in counts:
                counts[path] = 0
                order.append(path)
            counts[path] += 1
    threshold = max(1, len(sample) // 2)
    selected = [p for p in order if counts[p] >= threshold]
    if not selected:
        selected = order
    fields: list[dict] = []
    used: set[str] = set()
    for path in selected[:8]:
        base = "_".join(str(t) for t in path).strip()
        base = re.sub(r"\s+", "_", base)
        base = re.sub(r"[^0-9A-Za-z_\u4e00-\u9fff-]+", "_", base).strip("_")[:48]
        if not base:
            base = "field"
        name, n = base, 2
        while name in used:
            name = f"{base}_{n}"
            n += 1
        used.add(name)
        fields.append({"name": name, "json_path": format_json_path(list(path))})
    if not fields:
        fields = [{"name": "value", "json_path": "$"}]
    return fields


def _list_candidates(obj: Any, path: tuple[str | int, ...] = (),
                     depth: int = 0, out: list | None = None,
                     max_depth: int = 4):
    if out is None:
        out = []
    if depth > max_depth:
        return out
    if isinstance(obj, list):
        if obj and all(isinstance(x, dict) for x in obj):
            out.append((path, obj, "dicts"))
        elif obj and all(not isinstance(x, (dict, list)) for x in obj):
            out.append((path, obj, "scalars"))
        elif obj and isinstance(obj[0], dict):
            # 混合列表按 dict 处理（后续非 dict 项值会落空）
            if any(isinstance(x, dict) for x in obj):
                out.append((path, obj, "dicts"))
        return out
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, (dict, list)):
                _list_candidates(v, path + (str(k),), depth + 1, out, max_depth)
    return out


def _pick_list(candidates: list) -> tuple | None:
    if not candidates:
        return None
    best, best_score = None, None
    for path, items, kind in candidates:
        if kind == "scalars" and len(items) < 2:
            continue
        last = str(path[-1]).lower() if path else ""
        known = last in _LIST_HINT_KEYS
        score = min(len(items), 500) * 10 + (30 if known else 0) - len(path)
        if len(items) == 1:
            score -= 8
        if kind == "dicts":
            keys = set()
            for it in items[:10]:
                if isinstance(it, dict):
                    keys.update(str(k) for k in it.keys())
            score += min(len(keys), 10) * 2
        if best_score is None or score > best_score:
            best, best_score = (path, items, kind), score
    return best


def _next_value_from_dict(container: Any, base_tokens: tuple,
                          depth: int = 0) -> dict | None:
    if not isinstance(container, dict) or depth > 1:
        return None
    for key in _NEXT_VALUE_KEYS:
        if key in container:
            val = container[key]
            if isinstance(val, dict):
                val = val.get("href") or val.get("url") or val.get("next")
            if isinstance(val, str):
                raw = val.strip()
                if raw and raw.lower() not in {"null", "none", "false"}:
                    return {
                        "next_selector": format_json_path(list(base_tokens) + [key]),
                        "sample_next_href": raw,
                        "text": None,
                    }
    for wrapper in _NEXT_CONTAINER_KEYS:
        if wrapper in container and isinstance(container[wrapper], dict):
            hit = _next_value_from_dict(container[wrapper],
                                        base_tokens + (wrapper,), depth + 1)
            if hit:
                return hit
    return None


def _find_json_pagination(root: Any, list_path: tuple) -> dict | None:
    parent_tokens = list_path[:-1] if list_path else ()
    containers: list[tuple[tuple, Any]] = []
    if parent_tokens:
        parent = json_get(root, list(parent_tokens))
        if parent is not _JSON_MISSING and isinstance(parent, dict):
            containers.append((parent_tokens, parent))
    if isinstance(root, dict):
        containers.append(((), root))
    seen = set()
    for tokens, container in containers:
        if tokens in seen:
            continue
        seen.add(tokens)
        hit = _next_value_from_dict(container, tuple(tokens))
        if hit:
            return hit
    return None


def _json_title(root: Any) -> str | None:
    if isinstance(root, dict):
        for key in ("title", "name", "headline"):
            val = root.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()[:200]
    return None


def analyze_json_payload(data: Any, *,
                         script_selector: str | None = None) -> dict:
    """分析 JSON 数据结构，返回与 ``analyze_html`` 对齐的建议结果。"""
    candidates = _list_candidates(data)
    picked = _pick_list(candidates)
    title = _json_title(data)
    pagination = None
    collection = None
    suggested_spec: list[dict] = []
    preview_rows: list[dict] = []
    item_selector = None
    suggested_fields = None

    if picked is not None:
        path, items, kind = picked
        item_selector = format_json_path(list(path))
        fields = _infer_json_fields(items) if kind == "dicts" else [
            {"name": "value", "json_path": "$"}]
        suggested_spec = fields
        preview_rows = extract_json_rows(data, fields,
                                         item_selector=item_selector, max_rows=3)
        collection = {
            "mode": "json_list",
            "item_selector": item_selector,
            "fields": fields,
            "preview_rows": preview_rows,
            "row_count": len(items),
        }
        if script_selector:
            collection["json_script_selector"] = script_selector
        suggested_fields = fields
        pagination = _find_json_pagination(data, path)
    elif isinstance(data, dict):
        fields = _infer_json_fields([data])
        if fields:
            suggested_spec = fields
            row = extract_json_fields(data, fields)
            if any(_json_nonempty(v) for v in row.values()):
                preview_rows = [row]
    elif data is not None:
        fields = [{"name": "value", "json_path": "$"}]
        suggested_spec = fields
        if _json_nonempty(data):
            preview_rows = [{"value": data}]

    out = {
        "title": title,
        "tables": [],
        "field_candidates": [],
        "suggested_extraction_spec": suggested_spec,
        "suggested_collection": collection,
        "suggested_item_selector": item_selector,
        "suggested_fields": suggested_fields,
        "suggested_pagination": pagination,
        "preview_rows": preview_rows,
        "json_script_selector": script_selector,
    }
    return out


def try_parse_json_text(text: str) -> Any:
    """尝试把文本解析为 JSON；不是 JSON 返回 ``_JSON_MISSING``。"""
    if not isinstance(text, str):
        return _JSON_MISSING
    stripped = text.lstrip("\ufeff \t\r\n")
    if not stripped or stripped[0] not in "{[":
        return _JSON_MISSING
    try:
        return json.loads(stripped)
    except Exception:  # noqa: BLE001 — 不是 JSON 就走 HTML 分析
        return _JSON_MISSING