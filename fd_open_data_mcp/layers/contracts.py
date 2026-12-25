"""数据分层契约 v0 —— 纯数据结构与判定，不做 IO、不访问网络。

契约文档：docs/data-layers-contract.md

  L1 数据获取  -> RawCapture
  L2 数据处理  -> DatasetSpec / DatasetVersion / ConceptBinding
  L3 投研分析  -> QueryEnvelope（由 query.py 组装）
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any

SCHEMA_VERSION = "0"

ALLOWED_COLUMN_TYPES = ("str", "float", "int", "date", "datetime", "bool", "json")
ALLOWED_QUALITY_KINDS = (
    "rows_non_empty",
    "grain_unique",
    "period_not_null",
    "column_not_null_ratio",
    "numeric_non_negative",
)
IMPLICIT_QUALITY_CHECKS = ("rows_non_empty", "watermark_regressed")

_DATASET_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*\.[a-z0-9._-]+$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


# --------------------------------------------------------------------------
# 通用小工具
# --------------------------------------------------------------------------

def canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def sha256_hex(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


# --------------------------------------------------------------------------
# L1: RawCapture
# --------------------------------------------------------------------------

@dataclass
class RawCapture:
    capture_id: str
    source_id: str
    run_id: str
    fetched_at: str
    url: str
    http_status: int
    content_type: str | None
    content_hash: str
    bytes_ref: str
    bytes_size: int
    encoding: str | None = None
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> dict:
        return {
            "capture_id": self.capture_id,
            "source_id": self.source_id,
            "run_id": self.run_id,
            "fetched_at": self.fetched_at,
            "url": self.url,
            "http_status": self.http_status,
            "content_type": self.content_type,
            "content_hash": self.content_hash,
            "bytes_ref": self.bytes_ref,
            "bytes_size": self.bytes_size,
            "encoding": self.encoding,
            "schema_version": self.schema_version,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "RawCapture":
        return cls(
            capture_id=d["capture_id"],
            source_id=d["source_id"],
            run_id=d["run_id"],
            fetched_at=d["fetched_at"],
            url=d["url"],
            http_status=int(d["http_status"]),
            content_type=d.get("content_type"),
            content_hash=d["content_hash"],
            bytes_ref=d["bytes_ref"],
            bytes_size=int(d["bytes_size"]),
            encoding=d.get("encoding"),
            schema_version=d.get("schema_version", SCHEMA_VERSION),
        )


def make_capture_id(source_id: str, url: str, content_hash: str, fetched_at: str) -> str:
    digest = sha256_hex(f"{source_id}\n{url}\n{content_hash}\n{fetched_at}")
    return f"cap_{digest[:16]}"


def make_capture(
    *,
    source_id: str,
    run_id: str,
    url: str,
    fetched_at: str,
    http_status: int,
    content_type: str | None,
    raw: bytes,
    encoding: str | None = None,
) -> RawCapture:
    content_hash = sha256_hex(raw)
    return RawCapture(
        capture_id=make_capture_id(source_id, url, content_hash, fetched_at),
        source_id=source_id,
        run_id=run_id,
        fetched_at=fetched_at,
        url=url,
        http_status=int(http_status),
        content_type=content_type,
        content_hash=content_hash,
        bytes_ref=f"blobs/{content_hash[:2]}/{content_hash}",
        bytes_size=len(raw),
        encoding=encoding,
    )


# --------------------------------------------------------------------------
# L2: DatasetSpec
# --------------------------------------------------------------------------

@dataclass
class DatasetSpec:
    dataset_id: str
    source_id: str
    title: str
    grain: list[str]
    period_field: str
    columns: list[dict]
    parser: str
    quality: list[dict] = field(default_factory=list)
    freshness_slack_days: int = 3
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> dict:
        return {
            "dataset_id": self.dataset_id,
            "source_id": self.source_id,
            "title": self.title,
            "grain": list(self.grain),
            "period_field": self.period_field,
            "columns": [dict(c) for c in self.columns],
            "parser": self.parser,
            "quality": [dict(q) for q in self.quality],
            "freshness_slack_days": int(self.freshness_slack_days),
            "schema_version": self.schema_version,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "DatasetSpec":
        return cls(
            dataset_id=d["dataset_id"],
            source_id=d["source_id"],
            title=d.get("title", ""),
            grain=list(d["grain"]),
            period_field=d["period_field"],
            columns=[dict(c) for c in d["columns"]],
            parser=d["parser"],
            quality=[dict(q) for q in d.get("quality", [])],
            freshness_slack_days=int(d.get("freshness_slack_days", 3)),
            schema_version=d.get("schema_version", SCHEMA_VERSION),
        )

    def column_names(self) -> list[str]:
        return [c["name"] for c in self.columns]

    def column(self, name: str) -> dict | None:
        for c in self.columns:
            if c["name"] == name:
                return c
        return None

    def spec_hash(self) -> str:
        payload = self.to_dict()
        payload.pop("schema_version", None)
        return sha256_hex(canonical_json(payload))[:16]


def validate_spec(spec: DatasetSpec) -> None:
    """spec 不合法直接 ValueError（宁可起不来，也不带病进质量门）。"""
    if not _DATASET_ID_RE.match(spec.dataset_id or ""):
        raise ValueError(f"dataset_id 需形如 <source>.<name>（小写/点/短横）：{spec.dataset_id!r}")
    if not spec.source_id:
        raise ValueError("source_id 不能为空")
    if not spec.parser:
        raise ValueError("parser 不能为空")
    names = [c.get("name") for c in spec.columns]
    if not names or any(not n for n in names):
        raise ValueError("columns 不能为空且每列需有 name")
    if len(set(names)) != len(names):
        raise ValueError(f"columns 有重名：{names}")
    for c in spec.columns:
        if c.get("type") not in ALLOWED_COLUMN_TYPES:
            raise ValueError(f"列 {c.get('name')} 的 type 非法：{c.get('type')!r}")
    if not spec.grain:
        raise ValueError("grain 不能为空")
    for g in spec.grain:
        if g not in names:
            raise ValueError(f"grain 列 {g!r} 不在 columns 中")
    if spec.period_field not in names:
        raise ValueError(f"period_field {spec.period_field!r} 不在 columns 中")
    ids = set()
    for q in spec.quality:
        qid = q.get("id") or q.get("kind")
        if not qid:
            raise ValueError(f"quality 断言缺 id：{q}")
        if qid in ids:
            raise ValueError(f"quality 断言 id 重复：{qid}")
        ids.add(qid)
        kind = q.get("kind")
        if kind not in ALLOWED_QUALITY_KINDS:
            raise ValueError(f"quality 断言 kind 非法：{kind!r}")
        if "column" in q and q["column"] not in names:
            raise ValueError(f"quality 断言 {qid} 引用了不存在的列 {q['column']!r}")
        for col in q.get("columns", []) or []:
            if col not in names:
                raise ValueError(f"quality 断言 {qid} 引用了不存在的列 {col!r}")
    if not isinstance(spec.freshness_slack_days, int) or spec.freshness_slack_days < 0:
        raise ValueError("freshness_slack_days 需为 >=0 的整数")


# --------------------------------------------------------------------------
# L2: DatasetVersion + 质量门
# --------------------------------------------------------------------------

@dataclass
class DatasetVersion:
    dataset_id: str
    version: str
    spec_hash: str
    built_at: str
    rows_count: int
    watermark: str | None
    coverage: dict
    quality: dict
    lineage: dict
    rows: list[dict]
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> dict:
        return {
            "dataset_id": self.dataset_id,
            "version": self.version,
            "spec_hash": self.spec_hash,
            "built_at": self.built_at,
            "rows_count": self.rows_count,
            "watermark": self.watermark,
            "coverage": self.coverage,
            "quality": self.quality,
            "lineage": self.lineage,
            "rows": self.rows,
            "schema_version": self.schema_version,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "DatasetVersion":
        return cls(
            dataset_id=d["dataset_id"],
            version=d["version"],
            spec_hash=d["spec_hash"],
            built_at=d.get("built_at", ""),
            rows_count=int(d["rows_count"]),
            watermark=d.get("watermark"),
            coverage=d.get("coverage", {}),
            quality=d.get("quality", {}),
            lineage=d.get("lineage", {}),
            rows=d.get("rows", []),
            schema_version=d.get("schema_version", SCHEMA_VERSION),
        )


def coerce_value(value: Any, type_: str, where: str = "") -> Any:
    """按 spec 列类型归一；空串按 None；坏数据直接 ValueError（不猜、不填 0）。"""
    if value is None:
        return None
    if type_ == "str":
        s = str(value).strip()
        return s if s != "" else None
    if type_ in ("float", "int"):
        if isinstance(value, bool):
            raise ValueError(f"{where}: 布尔值不是数值 {value!r}")
        if isinstance(value, (int, float)):
            v = float(value)
        else:
            s = str(value).strip()
            if s == "":
                return None
            try:
                v = float(s)
            except ValueError as e:
                raise ValueError(f"{where}: 非数值 {value!r}") from e
        if v != v or v in (float("inf"), float("-inf")):
            raise ValueError(f"{where}: 非有限数值 {value!r}")
        if type_ == "int":
            iv = int(v)
            if iv != v:
                raise ValueError(f"{where}: 非整数 {value!r}")
            return iv
        return v
    if type_ == "date":
        s = str(value).strip()[:10]
        if not _DATE_RE.match(s):
            raise ValueError(f"{where}: 非日期 {value!r}")
        date.fromisoformat(s)
        return s
    if type_ == "datetime":
        return str(value).strip() or None
    if type_ == "bool":
        return bool(value)
    if type_ == "json":
        return value
    raise ValueError(f"未知列类型 {type_!r}")


def canonical_rows(spec: DatasetSpec, rows: list[dict]) -> list[dict]:
    """列按 spec 顺序补齐（缺列 -> None），未知列直接报错，类型按 spec 归一。"""
    names = spec.column_names()
    types = {c["name"]: c["type"] for c in spec.columns}
    out: list[dict] = []
    for i, row in enumerate(rows):
        extra = set(row) - set(names)
        if extra:
            raise ValueError(f"第 {i} 行含 spec 未声明的列：{sorted(extra)}")
        out.append({n: coerce_value(row.get(n), types[n], where=f"row[{i}].{n}") for n in names})
    return out


def _sorted_rows(rows: list[dict], grain: list[str]) -> list[dict]:
    def key(r: dict):
        return tuple("" if r.get(c) is None else str(r.get(c)) for c in grain)

    return sorted(rows, key=key)


def compute_version(rows: list[dict], grain: list[str]) -> str:
    """version 只由行内容决定（重排不换版本，内容变才换版本）。"""
    return sha256_hex(canonical_json(_sorted_rows(rows, grain)))[:16]


def _check_result(qid: str, kind: str, ok: bool, detail: str) -> dict:
    return {"id": qid, "kind": kind, "ok": bool(ok), "detail": detail}


def _run_one_check(q: dict, spec: DatasetSpec, rows: list[dict]) -> dict:
    qid = q.get("id") or q["kind"]
    kind = q["kind"]
    n = len(rows)
    if kind == "rows_non_empty":
        return _check_result(qid, kind, n > 0, f"rows_count={n}")
    if kind == "grain_unique":
        seen: set = set()
        dups: list = []
        for r in rows:
            k = tuple(r.get(c) for c in spec.grain)
            if k in seen:
                dups.append(k)
            else:
                seen.add(k)
        ok = not dups
        return _check_result(qid, kind, ok, f"grain={spec.grain} duplicates={len(dups)} sample={dups[:3]}")
    if kind == "period_not_null":
        bad = [r.get(spec.period_field) for r in rows if not isinstance(r.get(spec.period_field), str)
               or not _DATE_RE.match(r.get(spec.period_field))]
        return _check_result(qid, kind, not bad, f"period_field={spec.period_field} bad_or_null={len(bad)} sample={bad[:3]}")
    if kind == "column_not_null_ratio":
        col = q["column"]
        min_ratio = float(q.get("min_ratio", 0.5))
        non_null = sum(1 for r in rows if r.get(col) is not None)
        ratio = (non_null / n) if n else 0.0
        ok = n > 0 and ratio >= min_ratio
        return _check_result(qid, kind, ok, f"column={col} non_null={non_null}/{n} ratio={ratio:.3f} min_ratio={min_ratio}")
    if kind == "numeric_non_negative":
        cols = q.get("columns") or []
        bad_count = 0
        sample: list = []
        for col in cols:
            for r in rows:
                v = r.get(col)
                if v is None:
                    continue
                if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
                    bad_count += 1
                    if len(sample) < 3:
                        sample.append([col, v])
        return _check_result(qid, kind, bad_count == 0, f"columns={cols} negative_or_non_numeric={bad_count} sample={sample}")
    raise ValueError(f"不支持的 quality kind: {kind!r}")


def run_quality_checks(
    spec: DatasetSpec,
    rows: list[dict],
    *,
    watermark: str | None,
    prev_watermark: str | None = None,
) -> dict:
    """spec 声明断言 + 固定隐式闸（rows_non_empty / watermark_regressed）。"""
    declared = [dict(q) for q in spec.quality]
    declared_ids = {(q.get("id") or q["kind"]) for q in declared}
    if "rows_non_empty" not in declared_ids:
        declared.append({"id": "rows_non_empty", "kind": "rows_non_empty"})
    checks = [_run_one_check(q, spec, rows) for q in declared]

    if prev_watermark and watermark and watermark < prev_watermark:
        checks.append(_check_result("watermark_regressed", "watermark_regressed", False,
                                    f"watermark={watermark} < previous={prev_watermark}"))
    else:
        checks.append(_check_result("watermark_regressed", "watermark_regressed", True,
                                    f"watermark={watermark} previous={prev_watermark}"))
    return {"ok": all(c["ok"] for c in checks), "checks": checks}


def build_version(
    spec: DatasetSpec,
    rows: list[dict],
    *,
    capture_ids: list[str],
    prev_watermark: str | None = None,
    built_at: str | None = None,
) -> DatasetVersion:
    """L2 的唯一构建入口：canonical rows -> 质量门 -> version/watermark/coverage/lineage。"""
    validate_spec(spec)
    canon = canonical_rows(spec, rows)
    periods = [r[spec.period_field] for r in canon if r.get(spec.period_field)]
    watermark = max(periods) if periods else None
    coverage = {"min": min(periods) if periods else None, "max": watermark}
    quality = run_quality_checks(spec, canon, watermark=watermark, prev_watermark=prev_watermark)
    version = compute_version(canon, spec.grain)
    return DatasetVersion(
        dataset_id=spec.dataset_id,
        version=version,
        spec_hash=spec.spec_hash(),
        built_at=built_at or utc_now_iso(),
        rows_count=len(canon),
        watermark=watermark,
        coverage=coverage,
        quality=quality,
        lineage={"capture_ids": list(capture_ids), "parser": spec.parser},
        rows=_sorted_rows(canon, spec.grain),
    )


# --------------------------------------------------------------------------
# L2 语义子层: ConceptBinding
# --------------------------------------------------------------------------

@dataclass
class ConceptBinding:
    concept: str
    dataset_id: str
    column: str
    unit: str | None = None
    confidence: float = 1.0
    provenance: str = "manual"
    reviewed: bool = False

    def to_dict(self) -> dict:
        return {
            "concept": self.concept,
            "dataset_id": self.dataset_id,
            "column": self.column,
            "unit": self.unit,
            "confidence": float(self.confidence),
            "provenance": self.provenance,
            "reviewed": bool(self.reviewed),
        }

    @classmethod
    def from_dict(cls, d: dict) -> "ConceptBinding":
        return cls(
            concept=d["concept"],
            dataset_id=d["dataset_id"],
            column=d["column"],
            unit=d.get("unit"),
            confidence=float(d.get("confidence", 1.0)),
            provenance=d.get("provenance", "manual"),
            reviewed=bool(d.get("reviewed", False)),
        )

    def validate(self) -> None:
        if not self.concept or not self.dataset_id or not self.column:
            raise ValueError(f"binding 缺字段: {self.to_dict()}")
        if not (0.0 <= float(self.confidence) <= 1.0):
            raise ValueError(f"confidence 需在 0..1: {self.confidence}")