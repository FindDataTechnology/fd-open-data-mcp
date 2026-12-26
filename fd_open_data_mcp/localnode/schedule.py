"""UTC 入库、人话展示的排期（ai-native-substrate W3）。

两条规矩，从这里开始全仓统一：

1. **存的是 UTC**。``CrawlTask.cadence`` 与 FACET ``run-card.cadence`` 都是
   5 段 cron，语义固定 UTC（facet 契约要求 ``tz`` 显式，我们只写 ``"UTC"``）。
2. **给人看的不出现裸 cron**。``humanize_cron()`` 永远同时给出 UTC 时钟和本地
   时钟：「每天 22:00 UTC（Asia/Shanghai 次日 06:00）」。渲染层（看板/CLI/MCP
   返回）只用 ``schedule_view()``，不直接把 cron 丢给用户。

纯计算、无 IO、无网络；时区由 ``FD_DISPLAY_TZ``（默认 Asia/Shanghai）决定，
只影响**展示**，不影响到期判定（到期永远按 UTC 算）。
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

#: 常见频率的别名 → UTC cron。写到 ``CrawlTask.cadence`` 的别名在入库/渲染时
#: 统一展开成 cron，避免「同一个意思多种写法」。
#: - hourly：每小时第 17 分（避开整点高峰）
#: - daily ：UTC 22:00 = 北京次日 06:00（早上 8 点前落库）
#: - weekly：UTC 周日 22:00 = 北京周一 06:00
CADENCE_ALIASES: dict[str, str] = {
    "hourly": "17 * * * *",
    "daily": "0 22 * * *",
    "weekly": "0 22 * * 0",
}

DISPLAY_TZ_ENV = "FD_DISPLAY_TZ"
DEFAULT_DISPLAY_TZ = "Asia/Shanghai"

_WEEKDAY_CN = ("周日", "周一", "周二", "周三", "周四", "周五", "周六")

_ALL_MINUTES = frozenset(range(0, 60))
_ALL_HOURS = frozenset(range(0, 24))
_ALL_DOM = frozenset(range(1, 32))
_ALL_MONTHS = frozenset(range(1, 13))


def display_tz_name() -> str:
    """展示用时区名（只管显示，不管调度）。"""
    raw = (os.environ.get(DISPLAY_TZ_ENV) or "").strip()
    return raw or DEFAULT_DISPLAY_TZ


def as_utc(value) -> datetime | None:
    """把 datetime / ISO 串归一成 UTC aware datetime；None 透传。"""
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        value = datetime.fromisoformat(text)
    if not isinstance(value, datetime):
        raise TypeError(f"expected datetime or ISO string, got {type(value).__name__}")
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _iso_z(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ── cron 解析 ────────────────────────────────────────────────────────────────
def _parse_int(token: str, lo: int, hi: int, field: str) -> int:
    try:
        value = int(token)
    except ValueError as exc:
        raise ValueError(f"cron {field}: {token!r} is not an integer") from exc
    if value < lo or value > hi:
        raise ValueError(f"cron {field}: {value} out of range {lo}-{hi}")
    return value


def _parse_field(spec: str, lo: int, hi: int, field: str) -> tuple[frozenset[int], bool]:
    """解析一段 cron 字段，返回 (取值集合, 是否全量 `*`)。"""
    spec = spec.strip()
    if not spec:
        raise ValueError(f"cron {field}: empty field")
    if spec == "*":
        return frozenset(range(lo, hi + 1)), True
    values: set[int] = set()
    for part in spec.split(","):
        part = part.strip()
        if not part:
            raise ValueError(f"cron {field}: empty list item in {spec!r}")
        step = 1
        if "/" in part:
            part, step_text = part.split("/", 1)
            step = _parse_int(step_text, 1, hi, field)
        if part == "*":
            start, end = lo, hi
        elif "-" in part:
            a, b = part.split("-", 1)
            start = _parse_int(a, lo, hi, field)
            end = _parse_int(b, lo, hi, field)
            if start > end:
                raise ValueError(f"cron {field}: range {part!r} is reversed")
        else:
            start = end = _parse_int(part, lo, hi, field)
        values.update(range(start, end + 1, step))
    if not values:
        raise ValueError(f"cron {field}: {spec!r} matches nothing")
    return frozenset(values), False


@dataclass(frozen=True)
class CronSpec:
    """5 段 UTC cron。dow 用 0=周日..6=周六（7 归一为 0）。"""

    expr: str
    minute: frozenset[int]
    hour: frozenset[int]
    dom: frozenset[int]
    month: frozenset[int]
    dow: frozenset[int]
    dom_all: bool
    dow_all: bool

    def day_matches(self, day: date) -> bool:
        if day.month not in self.month:
            return False
        dom_ok = day.day in self.dom
        dow_ok = ((day.weekday() + 1) % 7) in self.dow
        if self.dom_all and self.dow_all:
            return True
        if self.dom_all:
            return dow_ok
        if self.dow_all:
            return dom_ok
        # Vixie cron：dom 与 dow 同时受限时取「或」。
        return dom_ok or dow_ok

    def matches(self, moment: datetime) -> bool:
        dt = as_utc(moment)
        return (
            dt.minute in self.minute
            and dt.hour in self.hour
            and self.day_matches(dt.date())
        )


def parse_cron(expr: str) -> CronSpec:
    """解析 5 段 cron，失败抛 ``ValueError``（带字段名，方便定位）。"""
    parts = (expr or "").split()
    if len(parts) != 5:
        raise ValueError(f"cron must have 5 fields (minute hour dom month dow): {expr!r}")
    minute, _ = _parse_field(parts[0], 0, 59, "minute")
    hour, _ = _parse_field(parts[1], 0, 23, "hour")
    dom, dom_all = _parse_field(parts[2], 1, 31, "dom")
    month, _ = _parse_field(parts[3], 1, 12, "month")
    dow_raw, dow_all = _parse_field(parts[4], 0, 7, "dow")
    dow = frozenset(0 if d == 7 else d for d in dow_raw)
    return CronSpec(
        expr=" ".join(parts), minute=minute, hour=hour, dom=dom, month=month,
        dow=dow, dom_all=dom_all, dow_all=dow_all,
    )


def normalize_cadence(cadence) -> str | None:
    """把 ``CrawlTask.cadence`` 归一成 5 段 UTC cron；空表示一次性任务。"""
    if cadence is None:
        return None
    if not isinstance(cadence, str):
        raise ValueError(f"cadence must be a string, got {type(cadence).__name__}")
    raw = " ".join(cadence.strip().lower().split())
    if not raw:
        return None
    expr = CADENCE_ALIASES.get(raw, raw)
    parse_cron(expr)  # 校验
    return expr


def cadence_with_tz(cadence) -> dict | None:
    """FACET ``run-card.cadence`` 形状：``{"cron": expr, "tz": "UTC"}``。"""
    expr = normalize_cadence(cadence)
    if expr is None:
        return None
    return {"cron": expr, "tz": "UTC"}


# ── 下一次触发 / 是否到期 ────────────────────────────────────────────────────
def next_run(cadence, after) -> datetime | None:
    """``after`` 之后（严格大于）的第一次触发时刻（UTC）；一次性任务返回 None。"""
    expr = normalize_cadence(cadence)
    if expr is None:
        return None
    spec = parse_cron(expr)
    base = as_utc(after) or datetime.now(timezone.utc)
    # 从下一分钟整点开始找：after 那一分钟里「之后」没有触发机会。
    anchor = base.replace(second=0, microsecond=0) + timedelta(minutes=1)
    hours = sorted(spec.hour)
    minutes = sorted(spec.minute)
    start_day = anchor.date()
    for offset in range(0, 366 * 2 + 1):  # 两年窗口足够覆盖 2/29 与任意月/周组合
        day = start_day + timedelta(days=offset)
        if not spec.day_matches(day):
            continue
        for hour in hours:
            for minute in minutes:
                candidate = datetime(day.year, day.month, day.day, hour, minute, tzinfo=timezone.utc)
                if candidate >= anchor:
                    return candidate
    return None


# ── 人话 ────────────────────────────────────────────────────────────────────
def _uniform_step(values: list[int]) -> int | None:
    if len(values) < 2:
        return None
    diffs = {b - a for a, b in zip(values, values[1:])}
    if len(diffs) == 1:
        step = diffs.pop()
        return step if step > 0 else None
    return None


def _dow_phrase(dow: frozenset[int]) -> str:
    if dow == frozenset({1, 2, 3, 4, 5}):
        return "工作日"
    if dow == frozenset({0, 6}):
        return "周末"
    days = sorted(dow)
    if days == [0, 1, 2, 3, 4, 5, 6]:
        return "每天"
    if len(days) == 1:
        return f"每{_WEEKDAY_CN[days[0]]}"
    return "每周" + "、".join(_WEEKDAY_CN[d] for d in days)


def _describe_shape(spec: CronSpec) -> str:
    """只描述「什么日子几点的 UTC」——本地时间由 ``humanize_cron`` 追加。"""
    minutes = sorted(spec.minute)
    hours = sorted(spec.hour)
    month_all = spec.month == _ALL_MONTHS
    all_hours = spec.hour == _ALL_HOURS
    all_mins = spec.minute == _ALL_MINUTES

    if all_hours and spec.dom_all and spec.dow_all and month_all:
        if all_mins:
            return "每分钟"
        if len(minutes) == 1:
            return f"每小时第 {minutes[0]:02d} 分"
        step = _uniform_step(minutes)
        if step is not None and minutes[0] == 0 and len(minutes) == 60 // step:
            return f"每 {step} 分钟"
        head = "、".join(f"{m:02d}" for m in minutes[:6])
        tail = "" if len(minutes) <= 6 else " 等"
        return f"每小时第 {head}{tail} 分"

    if len(minutes) == 1 and len(hours) == 1:
        clock = f"{hours[0]:02d}:{minutes[0]:02d} UTC"
        if spec.dow_all and spec.dom_all:
            return f"每天 {clock}"
        if spec.dow_all:
            days = "、".join(str(d) for d in sorted(spec.dom))
            return f"每月 {days} 日 {clock}"
        if spec.dom_all:
            return f"{_dow_phrase(spec.dow)} {clock}"
        days = "、".join(str(d) for d in sorted(spec.dom))
        return f"每月 {days} 日且{_dow_phrase(spec.dow)} {clock}"

    return f"自定义 cron「{spec.expr}」（UTC）"


def _local_clock_suffix(expr: str, tz_name: str, after: datetime) -> str:
    """取 after 之后第一次触发，换算到本地时区 —— 附注「（Asia/Shanghai 次日 06:00）」。"""
    try:
        tz = ZoneInfo(tz_name)
    except Exception:  # noqa: BLE001 — 时区名写错不该让排期炸掉
        return ""
    occurrence = next_run(expr, after)
    if occurrence is None:
        return ""
    local = occurrence.astimezone(tz)
    day_delta = (local.date() - occurrence.date()).days
    if day_delta == 0:
        day_word = ""
    elif day_delta == 1:
        day_word = "次日 "
    elif day_delta == -1:
        day_word = "前一日 "
    else:
        day_word = f"{day_delta:+d} 日 "
    return f"（{tz_name} {day_word}{local.strftime('%H:%M')}）"


def humanize_cron(expr, *, tz: str | None = None, after=None) -> str:
    """把 cron 翻成人话：UTC 时钟 + 本地时钟，两样都给。"""
    normalized = normalize_cadence(expr)
    if normalized is None:
        return "一次性（不重复）"
    spec = parse_cron(normalized)
    tz_name = tz or display_tz_name()
    reference = as_utc(after) or datetime.now(timezone.utc)
    shape = _describe_shape(spec)
    if tz_name.upper() == "UTC":
        return shape
    return f"{shape}{_local_clock_suffix(normalized, tz_name, reference)}"


def schedule_view(cadence, *, now=None, tz: str | None = None) -> dict:
    """渲染层唯一入口：排期三件套（cron / 人话 / 下次触发 UTC+本地）。

    未知 cadence 不抛——返回 ``valid: False`` 让调用方把它当坏数据展示/拒绝。
    """
    tz_name = tz or display_tz_name()
    raw = cadence if isinstance(cadence, str) else (None if cadence is None else str(cadence))
    if raw is None or not raw.strip():
        return {
            "cadence": None, "cron": None, "tz": "UTC", "valid": True,
            "human": "一次性（不重复）", "next_run_utc": None, "next_run_local": None,
        }
    try:
        expr = normalize_cadence(raw)
    except ValueError as exc:
        return {
            "cadence": raw, "cron": None, "tz": "UTC", "valid": False,
            "human": f"排期无效：{exc}", "next_run_utc": None, "next_run_local": None,
        }
    now_utc = as_utc(now) or datetime.now(timezone.utc)
    nxt = next_run(expr, now_utc)
    local = None
    if nxt is not None:
        try:
            local = nxt.astimezone(ZoneInfo(tz_name)).isoformat()
        except Exception:  # noqa: BLE001
            local = None
    return {
        "cadence": raw.strip(),
        "cron": expr,
        "tz": "UTC",
        "valid": True,
        "human": humanize_cron(expr, tz=tz_name, after=now_utc),
        "next_run_utc": _iso_z(nxt),
        "next_run_local": local,
    }