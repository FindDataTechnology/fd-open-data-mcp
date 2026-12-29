"""Source-discovery pipeline domain layer (former fd-scraw-harness, converged).

把 fd-scraw-harness 的领域能力并入 OpenDataMCP，作为**内部管理面（非 MCP 工具）**的确定性
工具后端（scope ``data:admin``）：

    discovery（一次发现运行）
      → candidates（候选数据源，带覆盖状态）
      → analyses（单页/单源结构分析，由调用方/agent 产出并回填）
      → manifests（DatasourceManifest YAML：draft → approved | rejected）

设计边界
--------
* **不调 LLM、不开浏览器**：发现（联网搜索）、页面分析、manifest 起草由
  Facet work 的 agent 完成；本模块只做落库、协议校验、覆盖率判定与审批决策。
  这样 harness 原有的「另一套 LLM 编排 + 另一套 MCP server + 另一套审批状态」
  全部退役，状态统一落 central ``fd_open_data`` 的既有四张镜像表
  （``discoveries`` / ``candidates`` / ``analyses`` / ``manifests``）。
* 表结构沿用既有 central DDL（``models.Discovery`` 等）；不新增迁移。
* 覆盖率是**对照已登记源**的确定性判定：``crawl_sources``（已落地平台源）
  + ``manifests``（未拒绝的 manifest，含 source_name/source_url）——
  同名或同 URL 前缀 = covered；同 host 不同路径 = partial；否则 new。
"""
from __future__ import annotations

import json
import urllib.parse
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from fd_open_data_mcp.models import (
    Analysis,
    Candidate,
    CrawlSource,
    Discovery,
    SourceManifest,
)

MANIFEST_STATUSES = ("draft", "approved", "rejected")
QUERY_TYPES = ("keyword", "url")
VALID_FREQUENCIES = ("realtime", "daily", "weekly", "monthly", "quarterly", "yearly")

#: Text columns keep at most this many chars from a caller-supplied value. The
#: harness stored whole DOM snapshots (megabytes); a bound keeps one rogue
#: analysis from bloating the row the panel polls every 15s.
_MAX_TEXT = 200_000


def _now_naive() -> datetime:
    """Naive UTC, matching the central tables' ``TIMESTAMP WITHOUT TIME ZONE``."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _text(value, *, limit: int = _MAX_TEXT) -> str | None:
    """Normalize optional free-text/structured fields to a bounded string."""
    if value is None:
        return None
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, default=str)
    if len(value) > limit:
        return value[:limit]
    return value


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


# ── DatasourceManifest validation (ported from fd-scraw-harness) ─────────────
def validate_manifest_yaml(yaml_text: str) -> dict:
    """Validate a DatasourceManifest YAML against fd-open-data-protocol.

    Returns ``{valid, name, label, source_url, functions, failures, warnings}``.
    Never raises on bad input — the failures list is the answer.
    """
    out: dict = {
        "valid": False, "name": None, "label": None, "source_url": None,
        "functions": [], "failures": [], "warnings": [],
    }

    def fail(path: str, message: str, expected: str | None = None) -> None:
        item = {"path": path, "message": message}
        if expected is not None:
            item["expected"] = expected
        out["failures"].append(item)

    if not isinstance(yaml_text, str) or not yaml_text.strip():
        fail("yaml", "manifest_yaml is empty")
        return out

    import yaml

    try:
        data = yaml.safe_load(yaml_text)
    except yaml.YAMLError as exc:
        fail("yaml", f"Invalid YAML syntax: {exc}")
        return out
    if not isinstance(data, dict):
        fail("root", "root must be a mapping/object", expected="object")
        return out

    from pydantic import ValidationError
    from fd_open_data_protocol.schema import DatasourceManifest

    try:
        manifest = DatasourceManifest.model_validate(data)
    except ValidationError as exc:
        for err in exc.errors():
            loc = ".".join(str(p) for p in err.get("loc", ()))
            fail(loc or "root", err.get("msg", "validation error"),
                 expected=str(err.get("type")))
        return out

    out["name"] = manifest.name
    out["label"] = manifest.label
    out["source_url"] = manifest.source_url
    out["functions"] = [f.command for f in manifest.functions]

    # Structural checks beyond the protocol model (same gates as harness).
    if not manifest.functions:
        fail("functions", "At least one function must be defined",
             expected="non-empty list")
    for i, func in enumerate(manifest.functions):
        fpath = f"functions[{i}]"
        if not (func.command or "").strip():
            fail(f"{fpath}.command", "command is required")
        col_names = [c.name for c in func.columns]
        if len(col_names) != len(set(col_names)):
            out["warnings"].append(f"{fpath} has duplicate column names")
        if func.frequency and func.frequency.lower() not in VALID_FREQUENCIES:
            out["warnings"].append(
                f"{fpath}.frequency '{func.frequency}' not one of: "
                + ", ".join(VALID_FREQUENCIES))
    all_columns = {c.name for f in manifest.functions for c in f.columns}
    for j, concept in enumerate(manifest.concepts):
        if concept.column not in all_columns:
            out["warnings"].append(
                f"concepts[{j}].column '{concept.column}' not found in any "
                "function's columns")
    if manifest.fetch is None:
        out["warnings"].append(
            "No fetch reference defined - no execution method specified")
    else:
        if not manifest.fetch.module and not manifest.fetch.runner:
            fail("fetch", "Must specify either 'module' or 'runner'",
                 expected="module=<path> or runner=<builtin>")
        elif manifest.fetch.module and ":" not in manifest.fetch.module:
            out["warnings"].append(
                f"fetch.module '{manifest.fetch.module}' may need format "
                "'package.module:func'")

    out["valid"] = not out["failures"]
    return out


# ── Coverage: candidate source vs already-registered sources ─────────────────
def _norm_url(url: str | None) -> tuple[str, str]:
    """Return (host, normalized path) for a URL; empty strings when unparsable."""
    if not url:
        return "", ""
    try:
        parts = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return "", ""
    host = (parts.hostname or "").lower()
    path = (parts.path or "").rstrip("/")
    return host, path


def _existing_sources(session: Session) -> list[dict]:
    """Every source that counts as already registered (crawl_sources + non-rejected manifests)."""
    entries: list[dict] = []
    for (source,) in session.query(CrawlSource.source).all():
        if source:
            entries.append({"source": source, "url": None, "via": "crawl_source",
                            "status": "approved"})
    rows = (session.query(SourceManifest)
            .filter(SourceManifest.status != "rejected")
            .order_by(SourceManifest.id.desc())
            .all())
    for m in rows:
        url = None
        name = m.source_name
        try:
            import yaml

            doc = yaml.safe_load(m.manifest_yaml or "")
            if isinstance(doc, dict):
                url = doc.get("source_url") or url
                name = name or doc.get("name")
        except Exception:  # noqa: BLE001 - invalid YAML must not break coverage
            pass
        entries.append({"source": name, "url": url, "via": "manifest",
                        "status": m.status, "manifest_id": m.id})
    return entries


def coverage_check(session: Session, *, url: str | None = None,
                   name: str | None = None) -> dict:
    """Deterministic coverage of a candidate (url and/or source name).

    covered: same source name, or same host with equal/nested path, against a
             landed crawl_source or an approved manifest.
    partial: same name/url only against a draft manifest, or same host with a
             different path.
    new:     no match at all.
    """
    if not url and not name:
        return {"error": "need_url_or_name", "detail":
                "pass url and/or name to check coverage"}
    host, path = _norm_url(url)
    name_l = (name or "").strip().lower()
    entries = _existing_sources(session)
    matches: list[dict] = []
    status = "new"

    def _worse(cur: str, new: str) -> str:
        order = {"new": 0, "partial": 1, "covered": 2}
        return new if order[new] > order[cur] else cur

    for e in entries:
        e_name = (e.get("source") or "").strip().lower()
        e_host, e_path = _norm_url(e.get("url"))
        confirmed = e.get("status") in (None, "approved")
        hit = None
        if name_l and e_name and name_l == e_name:
            hit = "name"
        elif host and e_host and host == e_host:
            if path == e_path or (path and e_path and (
                    path.startswith(e_path + "/") or e_path.startswith(path + "/"))):
                hit = "url"
            elif path != e_path:
                hit = "host"
        if hit == "host":
            status = _worse(status, "partial")
            matches.append({"source": e.get("source"), "via": e["via"],
                            "url": e.get("url"), "matched": "host",
                            "status": e.get("status")})
        elif hit:
            level = "covered" if confirmed else "partial"
            status = _worse(status, level)
            matches.append({"source": e.get("source"), "via": e["via"],
                            "url": e.get("url"), "matched": hit,
                            "status": e.get("status")})

    if status == "new" and matches:
        status = "partial"
    return {
        "status": status,
        "matches": matches[:20],
        "checked": {"url": url, "name": name},
    }


def _coverage_for_candidate(session: Session, cand: dict) -> tuple[str, str | None, int | None]:
    cov = coverage_check(session, url=cand.get("url"), name=cand.get("title"))
    status = cov.get("status", "new")
    details = json.dumps({"status": status, "matches": cov.get("matches", [])},
                         ensure_ascii=False)[:4000]
    score = cand.get("score")
    adjusted = None
    if isinstance(score, int):
        if status == "covered":
            adjusted = int(score * 0.3)
        elif status == "partial":
            adjusted = int(score * 0.7)
        else:
            adjusted = score
    return status, details, adjusted


# ── Discovery + candidates ───────────────────────────────────────────────────
def record_discovery(session: Session, *, query: str, query_type: str = "keyword",
                     candidates: list[dict] | None = None,
                     status: str = "discovered") -> dict:
    """Create one discovery run and its candidates (deduped by URL, scored)."""
    query = (query or "").strip()
    if not query:
        return {"error": "invalid_query", "detail": "query is required"}
    if query_type not in QUERY_TYPES:
        return {"error": "invalid_query_type",
                "detail": f"query_type must be one of {list(QUERY_TYPES)}"}
    if not isinstance(status, str) or not status.strip():
        return {"error": "invalid_status", "detail": "status must be non-empty"}

    norm: list[dict] = []
    seen: set[str] = set()
    for raw in candidates or []:
        if not isinstance(raw, dict):
            return {"error": "invalid_candidate",
                    "detail": "each candidate must be an object with a url"}
        url = (raw.get("url") or "").strip()
        if not url:
            return {"error": "invalid_candidate", "detail": "candidate missing url"}
        if url in seen:
            continue
        seen.add(url)
        score = raw.get("score")
        if score is not None:
            try:
                score = max(0, min(100, int(score)))
            except (TypeError, ValueError):
                return {"error": "invalid_candidate",
                        "detail": f"candidate score must be int: {raw.get('score')!r}"}
        norm.append({
            "url": url,
            "title": _text(raw.get("title"), limit=2000),
            "description": _text(raw.get("description"), limit=8000),
            "estimated_data_type": _text(raw.get("estimated_data_type"), limit=64),
            "score": score,
        })

    now = _now_naive()
    disc = Discovery(query=query, query_type=query_type, status=status,
                     created_at=now, updated_at=now)
    session.add(disc)
    session.flush()

    out_candidates: list[dict] = []
    for c in norm:
        cov_status, cov_details, adjusted = _coverage_for_candidate(session, c)
        row = Candidate(
            discovery_id=disc.id, url=c["url"], title=c["title"],
            description=c["description"],
            estimated_data_type=c["estimated_data_type"], score=c["score"],
            coverage_status=cov_status, coverage_details=cov_details,
            adjusted_score=adjusted, created_at=now,
        )
        session.add(row)
        session.flush()
        d = row.toDict()
        d["coverage"] = json.loads(cov_details)
        out_candidates.append(d)

    return {"discovery": disc.toDict(), "candidates": out_candidates}


def list_discoveries(session: Session, limit: int = 20) -> dict:
    """Recent discovery runs with candidate/manifest counts."""
    limit = max(1, min(int(limit), 100))
    rows = (session.query(Discovery)
            .order_by(Discovery.created_at.desc().nulls_last(), Discovery.id.desc())
            .limit(limit).all())
    out = []
    for d in rows:
        n_cands = session.query(Candidate).filter(Candidate.discovery_id == d.id).count()
        n_manifests = (session.query(SourceManifest)
                       .filter(SourceManifest.discovery_id == d.id).count())
        item = d.toDict()
        item.update({"candidates": n_cands, "manifests": n_manifests})
        out.append(item)
    return {"discoveries": out, "total": len(out)}


def discovery_detail(session: Session, discovery_id: int) -> dict:
    """A discovery run plus all its candidates (with coverage status)."""
    d = session.get(Discovery, discovery_id)
    if d is None:
        return {"error": "not_found", "discovery_id": discovery_id}
    cands = (session.query(Candidate)
             .filter(Candidate.discovery_id == discovery_id)
             .order_by(Candidate.score.desc().nulls_last(), Candidate.id.asc())
             .all())
    out = []
    for c in cands:
        item = c.toDict()
        if c.coverage_details:
            try:
                item["coverage"] = json.loads(c.coverage_details)
            except Exception:  # noqa: BLE001
                pass
        out.append(item)
    manifests = (session.query(SourceManifest)
                 .filter(SourceManifest.discovery_id == discovery_id)
                 .order_by(SourceManifest.id.desc()).all())
    return {
        "discovery": d.toDict(),
        "candidates": out,
        "manifests": [_manifest_brief(m) for m in manifests],
    }


# ── Page/source analysis ────────────────────────────────────────────────────
def save_analysis(session: Session, *, candidate_id: int, page_url: str | None = None,
                  page_title: str | None = None, dom_snapshot=None,
                  api_endpoints=None, data_tables=None, download_links=None,
                  forms=None, raw_analysis=None, status: str = "completed") -> dict:
    """Persist one analysis snapshot for a candidate (agent-supplied evidence)."""
    cand = session.get(Candidate, candidate_id)
    if cand is None:
        return {"error": "not_found", "candidate_id": candidate_id}
    url = (page_url or cand.url or "").strip()
    if not url:
        return {"error": "invalid_page_url", "detail": "page_url is required"}
    if not isinstance(status, str) or not status.strip():
        return {"error": "invalid_status", "detail": "status must be non-empty"}
    row = Analysis(
        candidate_id=cand.id, discovery_id=cand.discovery_id, page_url=url,
        page_title=_text(page_title, limit=2000),
        dom_snapshot=_text(dom_snapshot), api_endpoints=_text(api_endpoints),
        data_tables=_text(data_tables), download_links=_text(download_links),
        forms=_text(forms), raw_analysis=_text(raw_analysis),
        status=status.strip(), created_at=_now_naive(),
    )
    session.add(row)
    session.flush()
    return {"analysis": row.toDict(), "candidate_id": cand.id,
            "discovery_id": cand.discovery_id}


# ── Manifests: save / list / decide ─────────────────────────────────────────
def _manifest_brief(m: SourceManifest, landed: set[str] | None = None) -> dict:
    d = m.toDict()
    d.pop("manifest_yaml", None)
    if landed is not None:
        d["landed"] = bool(m.source_name) and m.source_name in landed
    return d


def list_manifests(session: Session, status: str | None = None,
                   limit: int = 20) -> dict:
    """Manifest queue / approved list (brief rows, no YAML)."""
    if status is not None and status not in MANIFEST_STATUSES:
        return {"error": "invalid_status",
                "detail": f"status must be one of {list(MANIFEST_STATUSES)}"}
    limit = max(1, min(int(limit), 100))
    q = session.query(SourceManifest)
    if status:
        q = q.filter(SourceManifest.status == status)
    rows = (q.order_by(SourceManifest.updated_at.desc().nulls_last(),
                       SourceManifest.id.desc()).limit(limit).all())
    landed = {r[0] for r in session.query(CrawlSource.source).all() if r[0]}
    return {"manifests": [_manifest_brief(m, landed) for m in rows],
            "total": len(rows)}


def save_manifest(session: Session, *, discovery_id: int, manifest_yaml: str,
                  analysis_id: int | None = None, model_used: str | None = None,
                  source_name: str | None = None) -> dict:
    """Validate + store a draft manifest (invalid YAML is refused, not stored)."""
    disc = session.get(Discovery, discovery_id)
    if disc is None:
        return {"saved": False, "error": "not_found", "discovery_id": discovery_id}
    if analysis_id is not None:
        an = session.get(Analysis, analysis_id)
        if an is None or an.discovery_id != discovery_id:
            return {"saved": False, "error": "analysis_not_in_discovery",
                    "analysis_id": analysis_id, "discovery_id": discovery_id}

    v = validate_manifest_yaml(manifest_yaml)
    if not v["valid"]:
        return {"saved": False, "valid": False, "failures": v["failures"],
                "warnings": v["warnings"]}

    name = (source_name or v.get("name") or "").strip()
    if not name:
        return {"saved": False, "valid": False,
                "failures": [{"path": "name", "message": "source name is required"}]}
    if len(name) > 128:
        return {"saved": False, "valid": False,
                "failures": [{"path": "name", "message": "source name exceeds 128 chars"}]}

    now = _now_naive()
    row = SourceManifest(
        discovery_id=discovery_id, analysis_id=analysis_id,
        manifest_yaml=manifest_yaml, source_name=name,
        model_used=_text(model_used, limit=128), status="draft",
        validation_error=None, created_at=now, updated_at=now,
    )
    session.add(row)
    session.flush()
    cov = coverage_check(session, url=v.get("source_url"), name=name)
    return {"saved": True, "valid": True, "manifest": _manifest_brief(row),
            "warnings": v["warnings"], "coverage": cov}


def decide_manifest(session: Session, *, manifest_id: int, decision: str,
                    reason: str | None = None) -> dict:
    """Approve or reject a draft manifest (only draft rows can be decided).

    Approve re-validates the stored YAML against the protocol — a draft that
    would fail validation can never become approved. Rejection keeps the row
    for audit; ``reason`` is recorded in ``validation_error`` prefixed with
    ``rejected:`` so the audit trail is not lost (there is no separate column).
    """
    if decision not in ("approve", "reject"):
        return {"ok": False, "error": "invalid_decision",
                "detail": "decision must be 'approve' or 'reject'"}
    m = session.get(SourceManifest, manifest_id)
    if m is None:
        return {"ok": False, "error": "not_found", "manifest_id": manifest_id}
    if m.status != "draft":
        return {"ok": False, "error": "invalid_state", "manifest_id": manifest_id,
                "status": m.status, "detail": "only draft manifests can be decided"}
    now = _now_naive()
    if decision == "reject":
        m.status = "rejected"
        m.validation_error = (f"rejected: {reason}" if reason else None)
        m.updated_at = now
        session.flush()
        landed = {r[0] for r in session.query(CrawlSource.source).all() if r[0]}
        return {"ok": True, "manifest": _manifest_brief(m, landed)}
    v = validate_manifest_yaml(m.manifest_yaml or "")
    if not v["valid"]:
        m.validation_error = json.dumps(v["failures"], ensure_ascii=False)[:4000]
        m.updated_at = now
        session.flush()
        return {"ok": False, "error": "invalid_manifest",
                "manifest_id": manifest_id, "failures": v["failures"]}
    m.status = "approved"
    m.validation_error = None
    m.updated_at = now
    session.flush()
    landed = {r[0] for r in session.query(CrawlSource.source).all() if r[0]}
    return {"ok": True, "manifest": _manifest_brief(m, landed)}

# ── Facet work run-card: source onboarding ──────────────────────────────────
SOURCE_ONBOARDING_CAPABILITY = "source-onboarding"


def _slug(text: str, limit: int = 40) -> str:
    import hashlib
    import re

    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:limit].strip("-")
    # non-latin queries (e.g. Chinese industry names) leave no ascii slug — keep
    # card ids unique per query with a short stable hash suffix.
    digest = hashlib.sha1((text or "").encode("utf-8")).hexdigest()[:6]
    return f"{s}-{digest}" if s else f"source-{digest}"


def source_onboarding_card(query: str, *, query_type: str = "keyword",
                           title: str | None = None,
                           seconds_max: int = 1800) -> dict:
    """Render a FACET ``run-card/1`` for a source-onboarding run.

    The card is claimed by a facet work harness node declaring capability
    ``source-onboarding``: the ACP agent runs the search/browse/manifest
    drafting (LLM work) and calls the ``source_discovery_*`` MCP tools for
    every state change. Acceptance is checked on the final agent text, which
    must contain ``"source_discovery_recorded"`` plus the recorded ids.
    """
    q = (query or "").strip()
    if not q:
        raise ValueError("query is required")
    if query_type not in QUERY_TYPES:
        raise ValueError(f"query_type must be one of {list(QUERY_TYPES)}")
    prompt = (
        f"按 fd-source-discovery 技能把数据源线索建成一条可审批的数据源登记：\n"
        f"- query={q!r}（{query_type}）\n"
        "步骤：1) 用你自己的搜索/浏览能力找候选源，逐个核对页面结构、是否有表格/API/下载链接；"
        "2) 调 source_discovery_record 落 discovery + candidates；"
        "3) 对最有价值的候选调 source_analysis_save；"
        "4) 起草 DatasourceManifest YAML，先 source_manifest_validate 再 source_manifest_save（存为 draft）；"
        "5) 调 source_manifests / source_discovery_list 核对落库结果。\n"
        "不要调用 source_manifest_decide（审批归人工/值守）；不要伪造数据或未经验证的 URL。"
        "最后一行输出 JSON：{\"source_discovery_recorded\": true, \"discovery_id\": ..., \"manifest_id\": ...}。"
    )
    return {
        "schema": "run-card/1",
        "id": f"fd-source-onboarding-{_slug(q)}",
        "title": title or f"建源：{q}",
        "input": {"prompt": prompt, "arguments": {"query": q, "query_type": query_type}},
        "requires": {"kinds": ["harness"], "capabilities": [SOURCE_ONBOARDING_CAPABILITY]},
        "acceptance": [
            {"id": "pipeline-recorded", "kind": "output-contains",
             "expect": "source_discovery_recorded"},
        ],
        "deadline": {"seconds_max": int(seconds_max)},
    }


if __name__ == "__main__":  # pragma: no cover - ops helper
    import sys

    args = [a for a in sys.argv[1:]]
    if len(args) >= 2 and args[0] == "card":
        qtype = "keyword"
        if "--url" in args:
            qtype = "url"
            args.remove("--url")
        print(json.dumps(source_onboarding_card(args[1], query_type=qtype),
                         ensure_ascii=False, indent=2))
    else:
        print("usage: python -m fd_open_data_mcp.source_discovery card <query> [--url]")
        sys.exit(2)
