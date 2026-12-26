"""斗南鲜花试点（dounan-flower-price）：L2 解析器 + DatasetSpec。

只做「HTML 字符串 -> 行 dict」的纯解析，不访问网络、不读原始字节文件、不懂调度。
（解析规则从 fd-industry-data/spiders/dounan-flower-price/spider.py 的
 `_parse_list_page` / `_parse_article` 拆出，口径保持一致：价格日期取自标题、
 无报价记 None 不填 0、表头不符整篇跳过。）
"""
from __future__ import annotations

import html as html_mod
import re

from .contracts import DatasetSpec

SOURCE_ID = "dounan-flower-price"
DATASET_ID = "dounan-flower-price.quotes"
PARSER = "dounan_flower.quotes@v1"
LIST_BASE = "https://nyncj.km.gov.cn/nygz/jgxq/"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

_ARTICLE_HREF_RE = re.compile(r'href="(/c/(\d{4}-\d{2}-\d{2})/(\d+)\.shtml)"')
_ITEM_TITLE_RE = re.compile(r"斗南花卉市场\s*(\d{4})年(\d{1,2})月(\d{1,2})日\s*花卉价格信息")
_HEADER_FIRST = "品名"
_NULL_TOKENS = frozenset({"", "-", "—", "–", "暂无", "/", "无"})
_EXPECTED_COLS = ("品名", "计量单位", "最高价", "最低价", "均价")
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ARTICLE_TITLE_META_RE = re.compile(r'<meta[^>]+name=["\']ArticleTitle["\'][^>]+content=["\']([^"\']+)["\']', re.I)
_PUBDATE_META_RE = re.compile(r'<meta[^>]+name=["\']PubDate["\'][^>]+content=["\']([^"\']+)["\']', re.I)
_H3_TITLE_RE = re.compile(r'<h3[^>]*class=["\']title["\'][^>]*>(.*?)</h3>', re.S)
_TITLE_TAG_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.S)


def _squash(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _num(text: str) -> float | None:
    raw = _squash(text)
    if raw in _NULL_TOKENS:
        return None
    cleaned = raw.replace(",", "").replace("，", "").replace("元", "")
    m = re.search(r"-?\d+(?:\.\d+)?", cleaned)
    if m is None:
        return None
    try:
        return float(m.group(0))
    except ValueError:
        return None


def _cells(row_html: str) -> list[str]:
    out: list[str] = []
    for cell in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row_html, re.S):
        out.append(_squash(html_mod.unescape(re.sub(r"<[^>]+>", "", cell))))
    return out


def decode_html(raw: bytes, encoding: str | None = None) -> str:
    """页面实测 UTF-8；仍按 utf-8 → gb18030 防御性解码。"""
    candidates = [encoding] if encoding else []
    for enc in [*candidates, "utf-8", "gb18030"]:
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def parse_list_items(page_html: str) -> list[dict]:
    """列表页 -> [{url, title, publish_date, url_date}]，保持页面顺序（发布倒序）。"""
    items: list[dict] = []
    for li in re.findall(r"<li[^>]*>(.*?)</li>", page_html, re.S):
        href = _ARTICLE_HREF_RE.search(li)
        if href is None:
            continue
        title_m = re.search(r"<a[^>]*>(.*?)</a>", li, re.S)
        if title_m is None:
            continue
        title = _squash(html_mod.unescape(re.sub(r"<[^>]+>", "", title_m.group(1))))
        if _ITEM_TITLE_RE.search(title) is None:
            continue
        span_m = re.search(r"<span[^>]*>(.*?)</span>", li, re.S)
        publish_date = (
            _squash(html_mod.unescape(re.sub(r"<[^>]+>", "", span_m.group(1))))
            if span_m
            else href.group(2)
        )
        items.append({
            "url": "https://nyncj.km.gov.cn" + href.group(1),
            "title": title,
            "publish_date": publish_date,
            "url_date": href.group(2),
        })
    return items


def price_date_of_title(title: str) -> str | None:
    """标题「...斗南花卉市场YYYY年M月D日花卉价格信息」-> YYYY-MM-DD；无则 None。"""
    m = _ITEM_TITLE_RE.search(title or "")
    if m is None:
        return None
    y, mo, d = (int(m.group(i)) for i in (1, 2, 3))
    return f"{y:04d}-{mo:02d}-{d:02d}"


def parse_article_meta(page_html: str, url: str | None = None) -> dict:
    """从正文页自身抽 title / publish_date（ArticleTitle、PubDate meta，退回 h3.title / <title>）。

    这样 L2 只读 raw 字节就能重放，不需要依赖列表页的 meta。
    """
    title = None
    m = _ARTICLE_TITLE_META_RE.search(page_html)
    if m:
        title = html_mod.unescape(m.group(1)).strip()
    if not title:
        m = _H3_TITLE_RE.search(page_html)
        if m:
            title = _squash(html_mod.unescape(re.sub(r"<[^>]+>", "", m.group(1))))
    if not title:
        m = _TITLE_TAG_RE.search(page_html)
        if m:
            title = _squash(html_mod.unescape(re.sub(r"<[^>]+>", "", m.group(1))))
    publish_date = None
    m = _PUBDATE_META_RE.search(page_html)
    if m:
        d = m.group(1).strip()[:10]
        if _DATE_ONLY_RE.match(d):
            publish_date = d
    return {"url": url, "title": title or "", "publish_date": publish_date}


def parse_article(page_html: str, meta: dict | None = None) -> list[dict]:
    """正文页 -> 品种报价行；标题无价格日期 / 无表 / 表头不符 → 返回 []（整篇跳过）。

    meta 可省：省缺时从正文页自身抽（parse_article_meta）；给了 meta 则以 meta 为准补齐。
    """
    page_meta = parse_article_meta(page_html, (meta or {}).get("url"))
    merged = dict(page_meta)
    for k, v in (meta or {}).items():
        if v not in (None, ""):
            merged[k] = v
    meta = merged
    price_date = price_date_of_title(meta.get("title", ""))
    if price_date is None:
        return []

    table_m = re.search(r"<table.*?</table>", page_html, re.S)
    if table_m is None:
        return []
    rows_html = re.findall(r"<tr.*?</tr>", table_m.group(0), re.S)
    header_seen = False
    out: list[dict] = []
    for row_html in rows_html:
        cells = _cells(row_html)
        if len(cells) != 5:
            continue  # 跨列表题行等
        if cells[0] == _HEADER_FIRST:
            header_seen = True
            if tuple(cells) != _EXPECTED_COLS:
                return []
            continue
        if not header_seen:
            continue
        item = cells[0].replace(" ", "")
        if not item:
            continue
        out.append({
            "price_date": price_date,
            "publish_date": meta.get("publish_date"),
            "item": item,
            "unit": html_mod.unescape(cells[1]),
            "price_high": _num(cells[2]),
            "price_low": _num(cells[3]),
            "price_avg": _num(cells[4]),
            "report_title": meta.get("title"),
            "report_url": meta.get("url"),
        })
    return out


def flower_spec() -> DatasetSpec:
    """斗南花卉日价数据集的声明（L2 自己的 spec，不引用 L3 概念/行业词）。"""
    price_unit_note = "单位见 unit 列（按品种不同，如 元/枝、元/扎）"
    return DatasetSpec(
        dataset_id=DATASET_ID,
        source_id=SOURCE_ID,
        title="斗南花卉市场日价（品种 × 单位）",
        grain=["price_date", "item", "unit"],
        period_field="price_date",
        parser=PARSER,
        columns=[
            {"name": "price_date", "type": "date", "unit": None, "nullable": False,
             "description": "价格日期（取自文章标题，非发布日期）"},
            {"name": "publish_date", "type": "date", "unit": None, "nullable": True,
             "description": "列表页发布日期（该源 T+1 发布）"},
            {"name": "item", "type": "str", "unit": None, "nullable": False, "description": "品种"},
            {"name": "unit", "type": "str", "unit": None, "nullable": False, "description": "计量单位"},
            {"name": "price_high", "type": "float", "unit": None, "nullable": True,
             "description": f"最高价；{price_unit_note}"},
            {"name": "price_low", "type": "float", "unit": None, "nullable": True,
             "description": f"最低价；{price_unit_note}"},
            {"name": "price_avg", "type": "float", "unit": None, "nullable": True,
             "description": f"均价；{price_unit_note}"},
            {"name": "report_title", "type": "str", "unit": None, "nullable": True, "description": "文章标题"},
            {"name": "report_url", "type": "str", "unit": None, "nullable": True, "description": "文章 URL"},
        ],
        quality=[
            {"id": "grain_unique", "kind": "grain_unique"},
            {"id": "period_not_null", "kind": "period_not_null"},
            {"id": "price_avg_not_null", "kind": "column_not_null_ratio", "column": "price_avg", "min_ratio": 0.5},
            {"id": "prices_non_negative", "kind": "numeric_non_negative",
             "columns": ["price_high", "price_low", "price_avg"]},
        ],
        freshness_slack_days=4,
    )