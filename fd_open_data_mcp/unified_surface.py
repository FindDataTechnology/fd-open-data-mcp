"""Unified six-tool data surface over the current open-data store.

The migration target is a small, stable vocabulary — ``capabilities``,
``discover``, ``list``, ``get``, ``read`` and ``coverage`` — instead of a
server-specific list of one-off tools.  This module implements those six
operations against the *current* main-branch models, keeping the legacy tools
in place as a compatibility layer while packs and skills move over.

Kinds supported at v1:

* ``concept`` — a statistical concept / indicator entry
* ``entity`` — a country / company / city / ... registry row
* ``observation`` — stored series rows (point read / series read)
* ``registry_entry`` — verified + registered unified indicator registry rows
* ``relationship`` — entity-graph edges for one entity
* vertical dataset resource kinds (hotel / restaurant / flower, plus their
  events, financials and series views) — each delegates to the existing
  domain reader rather than exposing a separate tool
* supporting vocabularies (concept_family, binding, provider, ...) that used to
  be one-off tools.

The default consumer MCP surface exposes only the six verbs below plus the two
cloud crawl-request tools (implemented in ``intake_tools.py``); retired legacy
names stay in ``tool_migrations.py`` as compatibility aliases only.
"""
from __future__ import annotations

import json
from functools import lru_cache
from typing import Any

from sqlalchemy import func, or_

from fd_open_data_mcp import db as dbmod
from fd_open_data_mcp.models import Concept, Entity, SemanticObservation

CURSOR_SEPARATOR = ":"

# Prefixes used by the vertical families that live in the same concept table
# (the registry carries their upstream indicators with these code prefixes).
KIND_CONCEPTS: dict[str, tuple[str, ...]] = {
    "yearbook_indicator": ("yearbook.", "yearbook:", "yb."),
    "city_wage": ("city_wage.", "city.wage.", "city_wage:"),
    "wb_indicator": ("world_bank.", "worldbank.", "wb."),
    "gta_variable": ("gta.", "gta_"),
    "city_variable": ("city.", "china_city.", "city_"),
    "restaurant_indicator": ("restaurant.", "restaurant_"),
    "hotel_indicator": ("hotel.", "hotel_"),
    "flower_indicator": ("flower.", "flower_"),
}

BASE_KINDS: tuple[str, ...] = (
    "concept",
    "entity",
    "observation",
    "registry_entry",
    "relationship",
)

#: Vertical dataset resources. Each operation maps 1:1 to an existing domain
#: reader; the MCP surface stays six verbs instead of regrowing 15 tools.
VERTICAL_SPECS: dict[str, dict[str, Any]] = {
    "hotel": {
        "description": "Hotel universe with per-company lane coverage.",
        "list": {
            "fn": "hotel_universe",
            "filters": ["region", "segment", "query", "code"],
            "call_args": ["region", "segment"],
            "records": ["companies"],
            "match_keys": ["code", "ticker", "name_zh", "name_en"],
        },
        "get": {
            "fn": "hotel_universe",
            "identity": ["company_code", "code", "ticker", "name", "name_zh", "name_en", "query"],
            "records": ["companies"],
            "match_keys": ["code", "ticker", "name_zh", "name_en"],
        },
    },
    "hotel_kpi": {
        "description": "Hotel company KPI by company_code + metric.",
        "read": {
            "fn": "hotel_kpi",
            "identity": ["company_code", "metric"],
            "filters": [],
        },
    },
    "hotel_series": {
        "description": "Hotel survey/demand series by concept code.",
        "read": {
            "fn": "hotel_series",
            "identity": ["code", "source_used", "entity_id"],
            "filters": ["start", "end", "limit"],
        },
    },
    "hotel_event": {
        "description": "Hotel company disclosure events.",
        "list": {
            "fn": "hotel_company_events",
            "filters": ["company_code", "limit"],
            "call_args": ["company_code", "limit"],
        },
    },
    "restaurant": {
        "description": "Restaurant universe with per-lane availability.",
        "list": {
            "fn": "restaurant_universe",
            "filters": ["region", "segment", "query", "code"],
            "call_args": ["region", "segment"],
            "records": ["entities"],
            "match_keys": ["code", "ticker", "name_zh", "name_en"],
        },
        "get": {
            "fn": "restaurant_universe",
            "identity": ["entity_id", "code", "ticker", "name", "name_zh", "name_en", "query"],
            "records": ["entities"],
            "match_keys": ["code", "ticker", "name_zh", "name_en"],
        },
    },
    "restaurant_event": {
        "description": "Restaurant company disclosure events.",
        "list": {
            "fn": "restaurant_company_events",
            "filters": ["entity_id", "ticker", "limit"],
            "call_args": ["entity_id", "ticker", "limit"],
        },
    },
    "restaurant_financial": {
        "description": "Restaurant company financial points.",
        "list": {
            "fn": "restaurant_company_financials",
            "filters": ["entity_id", "ticker", "concept", "limit"],
            "call_args": ["entity_id", "ticker", "concept", "limit"],
        },
    },
    "restaurant_series": {
        "description": "Restaurant series by concept code / source / entity.",
        "read": {
            "fn": "restaurant_series",
            "identity": ["code", "source_used", "entity_id"],
            "filters": [],
        },
    },
    "restaurant_sampling_notice": {
        "description": "Restaurant sampling / inspection notices.",
        "list": {
            "fn": "restaurant_sampling_notices",
            "filters": ["category", "limit"],
            "call_args": ["category", "limit"],
        },
    },
    "flower": {
        "description": "Flower universe: companies, Dounan commodities, AIPH countries.",
        "list": {
            "fn": "flower_universe",
            "filters": ["tier", "region", "query", "code"],
            "call_args": ["tier", "region"],
            "records": ["companies", "commodities", "countries"],
            "match_keys": ["code", "ticker", "name_zh", "name_en", "item_raw"],
        },
        "get": {
            "fn": "flower_universe",
            "identity": ["entity_id", "code", "ticker", "item", "name", "name_zh", "name_en", "query"],
            "records": ["companies", "commodities", "countries"],
            "match_keys": ["code", "ticker", "name_zh", "name_en", "item_raw"],
        },
    },
    "flower_price": {
        "description": "Flower commodity daily price series (calibers avg/high/low).",
        "read": {
            "fn": "flower_price_series",
            "identity": ["entity_id", "item"],
            "filters": ["calibers", "limit"],
        },
    },
    "flower_planted_area": {
        "description": "Flower planted-area series by product/country.",
        "read": {
            "fn": "flower_planted_area",
            "identity": ["product", "country"],
            "filters": ["limit"],
        },
    },
    "flower_financial": {
        "description": "Flower company financial points.",
        "list": {
            "fn": "flower_company_financials",
            "filters": ["entity_id", "ticker", "limit"],
            "call_args": ["entity_id", "ticker", "limit"],
        },
    },
    "flower_trade": {
        "description": "Flower trade rows by flow / HS code.",
        "list": {
            "fn": "flower_trade",
            "filters": ["flow", "hs_code", "limit"],
            "call_args": ["flow", "hs_code", "limit"],
        },
    },
}

#: Supporting list/get/read kinds collapsed from one-off legacy tools.
EXTRA_KINDS: dict[str, dict[str, Any]] = {
    "concept_family": {
        "description": "Curated semantic concept families.",
        "list": {"filters": ["limit", "cursor"]},
    },
    "binding": {
        "description": "Column-to-concept bindings.",
        "list": {"filters": ["concept_code", "limit", "cursor"]},
    },
    "concept_mapping": {
        "description": "External vocabulary mappings for concepts.",
        "list": {"filters": ["concept_id", "vocabulary", "term", "limit", "cursor"]},
    },
    "cnreport_rule": {
        "description": "CN-report extraction rule catalog (read-only).",
        "list": {"filters": ["indicator", "document_type", "module", "kind", "limit"]},
    },
    "provider": {
        "description": "Coverage providers by entity type.",
        "list": {"filters": ["entity_type", "detail"]},
    },
    "graph_query": {
        "description": "Entity graph traversal (bfs/dfs/neighbors/shortest_path/...).",
        "list": {
            "filters": ["algorithm", "start_entity_code", "end_entity_code",
                        "max_depth", "entity_type_filter"],
        },
    },
    "price": {
        "description": "Daily OHLCV price series by ontology identity.",
        "read": {
            "identity": ["entity_type", "code"],
            "filters": ["start", "end", "concepts", "source"],
        },
    },
    "crossborder_merchant": {
        "description": "Cross-border merchant authorization status.",
        "get": {"identity": ["platform"]},
    },
}

#: Kinds visible on the public visitor face (the six read tools remain the same).
PUBLIC_KINDS = frozenset({
    "concept", "entity", "observation", "registry_entry", "relationship",
})

KIND_FILTERS: dict[str, list[str]] = {
    "concept": ["code", "query", "entity_type", "concept_family", "measure",
                "unit", "frequency", "verified", "deprecated", "limit", "cursor"],
    "entity": ["entity_type", "code", "name", "limit", "cursor"],
    "observation": ["concept_id", "entity_type", "entity_id", "start", "end",
                    "source", "limit", "cursor"],
    "registry_entry": ["status", "source_db", "query", "limit", "cursor"],
    "relationship": ["entity_type", "code", "direction", "limit", "cursor"],
}

KIND_IDENTITY: dict[str, list[str]] = {
    "concept": ["concept_id", "code"],
    "entity": ["entity_id", "entity_type", "code", "name", "source", "identifier"],
    "observation": ["concept_id", "entity_type", "entity_id", "entity", "source"],
    "registry_entry": ["concept_id", "code", "semantic_code", "native_code"],
    "relationship": ["entity_type", "code", "direction"],
}


def _kind_meta(kind: str) -> dict[str, Any] | None:
    if kind in BASE_KINDS:
        return {
            "kind": kind,
            "operations": ["list", "get", "read", "coverage"],
            "filters": KIND_FILTERS[kind],
            "identity": KIND_IDENTITY[kind],
        }
    if kind in KIND_CONCEPTS:
        return {
            "kind": kind,
            "operations": ["list", "get", "read", "coverage"],
            "filters": ["query", "code", "entity_type", "limit", "cursor"],
            "identity": ["concept_id", "code"],
        }
    if kind in VERTICAL_SPECS:
        spec = VERTICAL_SPECS[kind]
        ops = [op for op in ("list", "get", "read", "coverage") if op in spec]
        filters: list[str] = []
        identity: list[str] = []
        for op in ("list", "read"):
            filters.extend(spec.get(op, {}).get("filters") or [])
        for op in ("get", "read"):
            identity.extend(spec.get(op, {}).get("identity") or [])
        return {
            "kind": kind,
            "description": spec.get("description"),
            "operations": ops,
            "filters": sorted(set(filters)),
            "identity": sorted(set(identity)),
        }
    if kind in EXTRA_KINDS:
        spec = EXTRA_KINDS[kind]
        ops = [op for op in ("list", "get", "read") if op in spec]
        filters = []
        identity = []
        for op in ("list", "read"):
            filters.extend(spec.get(op, {}).get("filters") or [])
        for op in ("get", "read"):
            identity.extend(spec.get(op, {}).get("identity") or [])
        return {
            "kind": kind,
            "description": spec.get("description"),
            "operations": ops,
            "filters": sorted(set(filters)),
            "identity": sorted(set(identity)),
        }
    return None


def all_kinds() -> list[str]:
    return (
        list(BASE_KINDS)
        + sorted(KIND_CONCEPTS)
        + sorted(VERTICAL_SPECS)
        + sorted(EXTRA_KINDS)
    )


def capabilities_payload(scope: str | None = None) -> dict[str, Any]:
    """Describe the kinds, filters and identity keys this surface accepts."""
    kinds = [_kind_meta(k) for k in all_kinds()]
    out: dict[str, Any] = {
        "surface": "unified-data-mcp/v2",
        "tools": [
            "capabilities", "discover", "list", "get", "read", "coverage",
            "crawl_request", "crawl_request_status",
        ],
        "read_tools": ["capabilities", "discover", "list", "get", "read", "coverage"],
        "cloud_crawl_tools": ["crawl_request", "crawl_request_status"],
        "kinds": [k for k in kinds if k],
        "notes": [
            "Six read tools cover all data kinds; two built-in crawl_request tools cover cloud crawl deployment requests.",
            "list/get return a cursor for pagination; read returns a points envelope (vertical kinds keep their rich domain envelope).",
            "Use capabilities first when a kind or filter name is unknown.",
            "Retired legacy tool names are not listed; use these verbs with the documented kind/filter.",
        ],
    }
    if scope:
        out["scope"] = scope
    return out


def _limit(filters: dict[str, Any], default: int = 50, maximum: int = 1000) -> int:
    raw = filters.get("limit", default)
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return default
    return max(1, min(n, maximum))


def _offset(filters: dict[str, Any], default: int = 0) -> int:
    raw = filters.get("cursor", default)
    if raw is None:
        return default
    if isinstance(raw, str) and CURSOR_SEPARATOR in raw:
        raw = raw.rsplit(CURSOR_SEPARATOR, 1)[-1]
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return default


def _cursor(offset: int, page: int, total: int | None = None) -> str | None:
    if total is not None:
        return f"offset{CURSOR_SEPARATOR}{offset + page}" if offset + page < total else None
    return None


def _json_safe(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (ValueError, TypeError):
            return value
    return value


def _session():
    return dbmod.get_database().get_session()


class _ToolSink:
    """Collect nested @mcp.tool functions from a domain registration module."""

    def __init__(self) -> None:
        self.tools: dict[str, Any] = {}

    def tool(self, *args: Any, **kwargs: Any):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn
        return deco


@lru_cache(maxsize=1)
def _vertical_fns() -> dict[str, Any]:
    """Materialize the domain readers once without building a FastMCP server."""
    from fd_open_data_mcp.coverage_tools import register_coverage_tools
    from fd_open_data_mcp.flower_tools import register_flower_tools
    from fd_open_data_mcp.hotel_tools import register_hotel_tools
    from fd_open_data_mcp.restaurant_tools import register_restaurant_tools

    sink = _ToolSink()
    for register in (
        register_hotel_tools,
        register_restaurant_tools,
        register_flower_tools,
        register_coverage_tools,
    ):
        register(sink)
    return dict(sink.tools)


def _vfn(name: str):
    fn = _vertical_fns().get(name)
    if fn is None:
        raise KeyError(f"vertical reader {name!r} is not registered")
    return fn


def _active_face_name() -> str:
    from fd_open_data_mcp.public_face import active_face

    return active_face()


def _public_guard(kind: str) -> dict[str, Any] | None:
    if _active_face_name() == "public" and kind not in PUBLIC_KINDS:
        return {
            "error": "not_available_on_public_face",
            "kind": kind,
            "detail": "this kind is available on the authenticated consumer face only",
        }
    return None


def _normalise_result(kind: str, result: Any) -> dict[str, Any]:
    if isinstance(result, dict):
        out = dict(result)
        out.setdefault("kind", kind)
        return out
    if isinstance(result, list):
        return {"kind": kind, "items": result, "count": len(result)}
    return {"kind": kind, "data": result}


def _records_matching(result: dict[str, Any], record_keys: list[str],
                      match_keys: list[str], query: str | None,
                      extra_filters: dict[str, Any] | None = None) -> dict[str, Any]:
    """Filter universe payload record lists by convenient code/query filters."""
    extra_filters = extra_filters or {}
    needles = [str(v).strip().lower() for v in (query, *extra_filters.values())
               if v is not None and str(v).strip()]
    if not needles:
        return result
    out = dict(result)
    matched = 0
    for key in record_keys:
        rows = out.get(key)
        if not isinstance(rows, list):
            continue
        kept = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            hay = " ".join(str(row.get(k) or "") for k in match_keys).lower()
            if all(n in hay for n in needles):
                kept.append(row)
        out[key] = kept
        matched += len(kept)
    out["matched_count"] = matched
    out["filters_applied"] = {k: v for k, v in {"query": query, **extra_filters}.items() if v is not None}
    return out


def _special_list(kind: str, filters: dict[str, Any]) -> dict[str, Any]:
    """List a vertical / supporting kind; validates operation-specific filters."""
    if kind in VERTICAL_SPECS:
        spec = VERTICAL_SPECS[kind]
        op = spec.get("list")
        if not op:
            return {"error": "unsupported_operation", "kind": kind, "operation": "list",
                    "supported": [o for o in ("list", "get", "read") if o in spec]}
        allowed = set(op.get("filters") or [])
        unknown = sorted(set(filters) - allowed)
        if unknown:
            return {"error": "unknown_filter", "kind": kind, "filters": unknown,
                    "supported": sorted(allowed)}
        call_args = op.get("call_args") or op.get("filters") or []
        kwargs = {k: filters[k] for k in call_args if filters.get(k) is not None}
        if "limit" in kwargs:
            kwargs["limit"] = _limit(filters, default=50, maximum=1000)
        try:
            result = _vfn(op["fn"])(**kwargs)
        except Exception as exc:  # noqa: BLE001
            return {"error": "list_failed", "kind": kind, "detail": str(exc)}
        normalised = _normalise_result(kind, result)
        if op.get("records"):
            normalised = _records_matching(
                normalised, op["records"], op.get("match_keys") or [],
                query=filters.get("query") or filters.get("code"),
            )
        return normalised

    spec = EXTRA_KINDS[kind]
    op = spec.get("list")
    if not op:
        return {"error": "unsupported_operation", "kind": kind, "operation": "list",
                "supported": [o for o in ("list", "get", "read") if o in spec]}
    allowed = set(op.get("filters") or [])
    unknown = sorted(set(filters) - allowed)
    if unknown:
        return {"error": "unknown_filter", "kind": kind, "filters": unknown,
                "supported": sorted(allowed)}
    limit, offset = _limit(filters), _offset(filters)
    try:
        if kind == "concept_family":
            from fd_open_data_mcp.semantic.concepts import list_concept_families as _list
            session = _session()
            try:
                rows = _list(session, limit=limit, offset=offset)
            finally:
                session.close()
            return {
                "kind": kind, "items": rows, "count": len(rows),
                "next_cursor": f"offset{CURSOR_SEPARATOR}{offset + len(rows)}" if len(rows) == limit else None,
            }
        if kind == "binding":
            from fd_open_data_mcp import server as srv
            rows = srv.list_bindings(concept_code=filters.get("concept_code"))
            page = rows[offset: offset + limit]
            return {"kind": kind, "items": page, "count": len(page), "total": len(rows),
                    "next_cursor": _cursor(offset, len(page), len(rows))}
        if kind == "concept_mapping":
            from fd_open_data_mcp import server as srv
            rows = srv.list_concept_mappings(
                concept_id=filters.get("concept_id"),
                vocabulary=filters.get("vocabulary"),
                term=filters.get("term"),
            )
            page = rows[offset: offset + limit]
            return {"kind": kind, "items": page, "count": len(page), "total": len(rows),
                    "next_cursor": _cursor(offset, len(page), len(rows))}
        if kind == "cnreport_rule":
            from fd_open_data_mcp import server as srv
            result = srv.list_cnreport_rules(
                indicator=filters.get("indicator"),
                document_type=filters.get("document_type"),
                module=filters.get("module"),
                kind=filters.get("kind"),
                limit=limit,
            )
            return _normalise_result(kind, result)
        if kind == "provider":
            result = _vfn("coverage_providers")(
                entity_type=filters.get("entity_type"),
                detail=bool(filters.get("detail", False)),
            )
            return _normalise_result(kind, result)
        if kind == "graph_query":
            from fd_open_data_mcp import server as srv
            algorithm = filters.get("algorithm")
            start_code = filters.get("start_entity_code")
            if not algorithm or not start_code:
                return {"error": "filter_required", "kind": kind,
                        "filters": ["algorithm", "start_entity_code"]}
            result = srv.graph_search(
                algorithm=algorithm,
                start_entity_code=start_code,
                end_entity_code=filters.get("end_entity_code"),
                max_depth=int(filters.get("max_depth") or 3),
                entity_type_filter=filters.get("entity_type_filter"),
            )
            return _normalise_result(kind, result)
    except Exception as exc:  # noqa: BLE001
        return {"error": "list_failed", "kind": kind, "detail": str(exc)}
    return {"error": "unknown_kind", "kind": kind, "supported": all_kinds()}


def _special_get(kind: str, identity: dict[str, Any]) -> dict[str, Any]:
    if kind in VERTICAL_SPECS:
        spec = VERTICAL_SPECS[kind]
        op = spec.get("get")
        if not op:
            return {"error": "unsupported_operation", "kind": kind, "operation": "get",
                    "supported": [o for o in ("list", "get", "read") if o in spec]}
        allowed = set(op.get("identity") or [])
        unknown = sorted(set(identity) - allowed)
        if unknown:
            return {"error": "unknown_identity", "kind": kind, "identity": unknown,
                    "supported": sorted(allowed)}
        try:
            result = _vfn(op["fn"])()
        except Exception as exc:  # noqa: BLE001
            return {"error": "get_failed", "kind": kind, "detail": str(exc)}
        if not isinstance(result, dict):
            return {"error": "not_found", "kind": kind, "identity": identity}
        needles = [str(v).strip().lower() for v in identity.values()
                   if v is not None and str(v).strip()]
        if not needles:
            return {"error": "identity_required", "kind": kind,
                    "detail": "provide one of: " + ", ".join(sorted(allowed))}
        matches: list[dict[str, Any]] = []
        for list_key in op.get("records") or []:
            for row in result.get(list_key) or []:
                if not isinstance(row, dict):
                    continue
                hay = " ".join(str(row.get(k) or "") for k in (op.get("match_keys") or [])).lower()
                if all(n in hay for n in needles):
                    matches.append(row)
        if not matches:
            return {"error": "not_found", "kind": kind, "identity": identity}
        if len(matches) == 1:
            return {"kind": kind, "item": matches[0]}
        return {"kind": kind, "ambiguous": True,
                "matches": matches[:20], "count": len(matches)}
    if kind == "crossborder_merchant":
        allowed = set(EXTRA_KINDS[kind]["get"]["identity"])
        unknown = sorted(set(identity) - allowed)
        if unknown:
            return {"error": "unknown_identity", "kind": kind, "identity": unknown,
                    "supported": sorted(allowed)}
        from fd_open_data_mcp import server as srv
        return _normalise_result(kind, srv.crossborder_merchant_status(
            platform=identity.get("platform") or "tiktok_shop"))
    return {"error": "unsupported_operation", "kind": kind, "operation": "get",
            "supported": [o for o in ("list", "get", "read") if o in (VERTICAL_SPECS.get(kind) or EXTRA_KINDS.get(kind) or {})]}


def _special_read(kind: str, identity: dict[str, Any],
                  filters: dict[str, Any]) -> dict[str, Any]:
    if kind in VERTICAL_SPECS:
        spec = VERTICAL_SPECS[kind]
        op = spec.get("read")
        if not op:
            return {"error": "unsupported_operation", "kind": kind, "operation": "read",
                    "supported": [o for o in ("list", "get", "read") if o in spec]}
        allowed_identity = set(op.get("identity") or [])
        allowed_filters = set(op.get("filters") or [])
        unknown_i = sorted(set(identity) - allowed_identity)
        unknown_f = sorted(set(filters) - allowed_filters)
        if unknown_i or unknown_f:
            return {"error": "unknown_argument", "kind": kind,
                    "identity": unknown_i, "filters": unknown_f,
                    "supported_identity": sorted(allowed_identity),
                    "supported_filters": sorted(allowed_filters)}
        merged: dict[str, Any] = {}
        for source in (identity, filters):
            for key, value in source.items():
                if value is not None:
                    merged[key] = value
        if "limit" in merged:
            merged["limit"] = _limit(merged, default=50, maximum=1000)
        try:
            result = _vfn(op["fn"])(**merged)
        except Exception as exc:  # noqa: BLE001
            return {"error": "read_failed", "kind": kind, "detail": str(exc)}
        return _normalise_result(kind, result)
    if kind == "price":
        allowed_identity = set(EXTRA_KINDS[kind]["read"]["identity"])
        allowed_filters = set(EXTRA_KINDS[kind]["read"]["filters"])
        unknown_i = sorted(set(identity) - allowed_identity)
        unknown_f = sorted(set(filters) - allowed_filters)
        if unknown_i or unknown_f:
            return {"error": "unknown_argument", "kind": kind,
                    "identity": unknown_i, "filters": unknown_f,
                    "supported_identity": sorted(allowed_identity),
                    "supported_filters": sorted(allowed_filters)}
        entity_type = identity.get("entity_type")
        code = identity.get("code")
        start = filters.get("start")
        end = filters.get("end")
        if not (entity_type and code and start and end):
            return {"error": "identity_or_filter_required", "kind": kind,
                    "detail": "provide identity.entity_type, identity.code, filters.start, filters.end"}
        from fd_open_data_mcp import server as srv
        try:
            result = srv.price_series(
                entity_type=str(entity_type), code=str(code),
                start=str(start), end=str(end),
                concepts=filters.get("concepts"), source=filters.get("source") or "",
            )
        except Exception as exc:  # noqa: BLE001
            return {"error": "read_failed", "kind": kind, "detail": str(exc)}
        return _normalise_result(kind, result)
    return {"error": "unsupported_operation", "kind": kind, "operation": "read",
            "supported": [o for o in ("list", "get", "read") if o in (VERTICAL_SPECS.get(kind) or EXTRA_KINDS.get(kind) or {})]}


def _concept_out(c: Concept) -> dict[str, Any]:
    row = c.toDict()
    row["kind"] = "concept"
    row["identity"] = {"concept_id": c.id, "code": c.code}
    return row


def _entity_out(e: Entity, include_metadata: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": e.id,
        "entity_type": e.entity_type,
        "code": e.code,
        "name_en": e.name_en,
        "name_zh": e.name_zh,
        "kind": "entity",
    }
    if include_metadata:
        out["metadata"] = _json_safe(e.metadata_json)
    return out


def _match_concept(c: Concept, kind: str) -> bool:
    prefixes = KIND_CONCEPTS.get(kind, ())
    return any(c.code.startswith(p) for p in prefixes)


def _resolve_concept(session, identity: dict[str, Any]) -> Concept | None:
    cid = identity.get("concept_id")
    if cid is not None:
        try:
            return session.get(Concept, int(cid))
        except (TypeError, ValueError):
            pass
    code = identity.get("code") or identity.get("semantic_code") or identity.get("native_code")
    if code:
        return (session.query(Concept)
                .filter(or_(Concept.code == str(code), Concept.code == str(code).strip()))
                .order_by(Concept.id)
                .first())
    return None


def _resolve_entity(session, identity: dict[str, Any]) -> tuple[dict[str, Any] | None, dict | None]:
    """Resolve an entity identity, returning (record, error)."""
    source = identity.get("source")
    identifier = identity.get("identifier")
    if source and identifier:
        from fd_open_data_mcp.entities.resolver import find_entity_by_identifier

        match = find_entity_by_identifier(session, source, identifier)
        return (match, None) if match else (None, {"error": "not_found", "identity": identity})

    eid = identity.get("entity_id")
    if eid is not None:
        try:
            entity = session.get(Entity, int(eid))
        except (TypeError, ValueError):
            entity = None
        if entity is None:
            return None, {"error": "not_found", "identity": identity}
        out = _entity_out(entity, include_metadata=True)
        if source:
            from fd_open_data_mcp.entities.resolver import resolve_identifier

            out["identifier"] = resolve_identifier(session, entity.entity_type, entity.id, source)
        return out, None

    etype = identity.get("entity_type")
    code = identity.get("code")
    if etype and code:
        entity = (session.query(Entity)
                  .filter(Entity.entity_type == etype, Entity.code == str(code))
                  .first())
        return (_entity_out(entity, include_metadata=True), None) if entity else (
            None, {"error": "not_found", "identity": identity})

    name = identity.get("name") or identity.get("query")
    if name:
        q = session.query(Entity)
        if etype:
            q = q.filter(Entity.entity_type == etype)
        like = f"%{name}%"
        matches = (q.filter(or_(Entity.code == str(name),
                                Entity.name_en.ilike(like),
                                Entity.name_zh.ilike(like)))
                   .order_by(Entity.entity_type, Entity.code)
                   .limit(20)
                   .all())
        if not matches:
            return None, {"error": "not_found", "identity": identity}
        if len(matches) == 1:
            return _entity_out(matches[0], include_metadata=True), None
        return {
            "kind": "entity",
            "ambiguous": True,
            "matches": [_entity_out(e) for e in matches],
        }, None

    return None, {"error": "identity_required", "kind": "entity",
                  "detail": "provide entity_id, entity_type+code, name or source+identifier"}


def list_items(kind: str, filters: dict[str, Any] | None = None,
               scope: str | None = None) -> dict[str, Any]:
    """List items of one kind (see capabilities)."""
    filters = dict(filters or {})
    meta = _kind_meta(kind)
    if meta is None:
        return {"error": "unknown_kind", "kind": kind, "supported": all_kinds()}
    guard = _public_guard(kind)
    if guard:
        return guard
    if kind in VERTICAL_SPECS or kind in EXTRA_KINDS:
        return _special_list(kind, filters)
    unknown = sorted(set(filters) - set(meta["filters"]))
    if unknown:
        return {"error": "unknown_filter", "kind": kind, "filters": unknown,
                "supported": meta["filters"]}

    limit, offset = _limit(filters), _offset(filters)
    session = _session()
    try:
        if kind == "concept" or kind in KIND_CONCEPTS:
            q = session.query(Concept)
            if _active_face_name() == "public":
                q = q.filter(Concept.verified.is_(True), Concept.deprecated.is_(False))
            if kind in KIND_CONCEPTS:
                prefixes = KIND_CONCEPTS[kind]
                q = q.filter(or_(*[Concept.code.startswith(p) for p in prefixes]))
            if filters.get("entity_type"):
                q = q.filter(Concept.entity_type == filters["entity_type"])
            if filters.get("concept_family"):
                q = q.filter(Concept.concept_code == filters["concept_family"])
            if filters.get("measure"):
                q = q.filter(Concept.measure == filters["measure"])
            if filters.get("unit"):
                q = q.filter(Concept.unit == filters["unit"])
            if filters.get("frequency"):
                q = q.filter(Concept.frequency == filters["frequency"])
            if "verified" in filters:
                q = q.filter(Concept.verified.is_(bool(filters["verified"])))
            if "deprecated" in filters:
                q = q.filter(Concept.deprecated.is_(bool(filters["deprecated"])))
            query = filters.get("query") or filters.get("code")
            if query:
                like = f"%{str(query).strip()}%"
                q = q.filter(or_(Concept.code.ilike(like), Concept.name_en.ilike(like),
                                 Concept.name_zh.ilike(like)))
            total = q.count()
            rows = (q.order_by(Concept.entity_type, Concept.code, Concept.id)
                    .offset(offset).limit(limit).all())
            return {"kind": kind, "items": [_concept_out(c) for c in rows],
                    "count": len(rows), "total": total, "next_cursor": _cursor(offset, len(rows), total)}

        if kind == "entity":
            q = session.query(Entity)
            if filters.get("entity_type"):
                q = q.filter(Entity.entity_type == filters["entity_type"])
            if filters.get("code"):
                q = q.filter(Entity.code == str(filters["code"]))
            if filters.get("name"):
                like = f"%{filters['name']}%"
                q = q.filter(or_(Entity.name_en.ilike(like), Entity.name_zh.ilike(like)))
            total = q.count()
            rows = (q.order_by(Entity.entity_type, Entity.code, Entity.id)
                    .offset(offset).limit(limit).all())
            return {"kind": kind, "items": [_entity_out(e) for e in rows],
                    "count": len(rows), "total": total,
                    "next_cursor": _cursor(offset, len(rows), total)}

        if kind == "observation":
            concept_id = filters.get("concept_id")
            if concept_id is None:
                return {"error": "filter_required", "kind": kind, "filter": "concept_id"}
            q = session.query(
                SemanticObservation.entity_type,
                SemanticObservation.entity_id,
                func.count().label("rows"),
                func.min(SemanticObservation.date).label("first_date"),
                func.max(SemanticObservation.date).label("latest_date"),
            ).filter(SemanticObservation.concept_id == int(concept_id))
            if filters.get("entity_type"):
                q = q.filter(SemanticObservation.entity_type == filters["entity_type"])
            if filters.get("entity_id") is not None:
                q = q.filter(SemanticObservation.entity_id == int(filters["entity_id"]))
            if filters.get("start"):
                q = q.filter(SemanticObservation.date >= str(filters["start"]))
            if filters.get("end"):
                q = q.filter(SemanticObservation.date <= str(filters["end"]))
            if filters.get("source"):
                q = q.filter(SemanticObservation.source_used == filters["source"])
            q = q.group_by(SemanticObservation.entity_type, SemanticObservation.entity_id)
            total = q.count()
            rows = (q.order_by(SemanticObservation.entity_type, SemanticObservation.entity_id)
                    .offset(offset).limit(limit).all())
            items = [{
                "kind": "observation",
                "identity": {"concept_id": int(concept_id),
                             "entity_type": r.entity_type, "entity_id": r.entity_id},
                "entity_type": r.entity_type,
                "entity_id": r.entity_id,
                "row_count": int(r.rows),
                "first_date": r.first_date,
                "latest_date": r.latest_date,
            } for r in rows]
            return {"kind": kind, "items": items, "count": len(items),
                    "total": total, "next_cursor": _cursor(offset, len(items), total)}

        if kind == "registry_entry":
            from fd_open_data_mcp.semantic.registry_catalog import list_registry_entries

            status = filters.get("status")
            if status is not None and status not in ("verified", "registered"):
                return {"error": "invalid_filter", "filter": "status",
                        "detail": "status must be verifier/registered or omitted"}
            rows = list_registry_entries(session, status=status, limit=1000, offset=0)
            if filters.get("source_db"):
                rows = [r for r in rows if r.get("source_db") == filters["source_db"]]
            if filters.get("query"):
                needle = str(filters["query"]).lower()
                rows = [r for r in rows if needle in json.dumps(r, ensure_ascii=False).lower()]
            total = len(rows)
            page = rows[offset: offset + limit]
            items = [dict(r, kind="registry_entry") for r in page]
            return {"kind": kind, "items": items, "count": len(items),
                    "total": total, "next_cursor": _cursor(offset, len(items), total)}

        if kind == "relationship":
            etype, code = filters.get("entity_type"), filters.get("code")
            if not (etype and code):
                return {"error": "filter_required", "kind": kind,
                        "filters": ["entity_type", "code"]}
            from fd_open_data_mcp.entity_graph_tools import list_relationships

            rows = list_relationships(etype, code, filters.get("direction", "outgoing"))
            page = rows[offset: offset + limit]
            return {"kind": kind, "items": [dict(r, kind="relationship") for r in page],
                    "count": len(page), "total": len(rows),
                    "next_cursor": _cursor(offset, len(page), len(rows))}
    except Exception as exc:  # noqa: BLE001 — explicit structured error, not a crash
        return {"error": "list_failed", "kind": kind, "detail": str(exc)}
    finally:
        session.close()

    return {"error": "unknown_kind", "kind": kind, "supported": all_kinds()}


def get_item(kind: str, identity: dict[str, Any] | None = None,
             scope: str | None = None) -> dict[str, Any]:
    """Fetch one item by identity."""
    identity = dict(identity or {})
    meta = _kind_meta(kind)
    if meta is None:
        return {"error": "unknown_kind", "kind": kind, "supported": all_kinds()}
    guard = _public_guard(kind)
    if guard:
        return guard
    if kind in VERTICAL_SPECS or kind in EXTRA_KINDS:
        return _special_get(kind, identity)
    session = _session()
    try:
        if kind == "concept" or kind in KIND_CONCEPTS:
            c = _resolve_concept(session, identity)
            if c is None:
                return {"error": "not_found", "kind": kind, "identity": identity}
            if kind in KIND_CONCEPTS and not _match_concept(c, kind):
                return {"error": "not_found", "kind": kind, "identity": identity,
                        "detail": "concept does not belong to this kind"}
            if _active_face_name() == "public" and (not c.verified or c.deprecated):
                return {"error": "not_available_on_public_face", "kind": kind,
                        "identity": identity,
                        "detail": "only verified, non-deprecated concepts are public"}
            return {"kind": kind, "item": _concept_out(c)}

        if kind == "entity":
            item, err = _resolve_entity(session, identity)
            if err:
                return err
            if item.get("ambiguous"):
                return item
            return {"kind": kind, "item": item}

        if kind == "registry_entry":
            code = identity.get("semantic_code") or identity.get("native_code") or identity.get("code")
            if not code:
                return {"error": "identity_required", "kind": kind,
                        "detail": "provide semantic_code, native_code or code"}
            from fd_open_data_mcp.semantic.registry_catalog import list_registry_entries

            rows = list_registry_entries(session, status=None, limit=5000, offset=0)
            for r in rows:
                if r.get("semantic_code") == code or r.get("native_code") == code:
                    return {"kind": kind, "item": dict(r, kind=kind)}
            return {"error": "not_found", "kind": kind, "identity": identity}

        if kind == "observation":
            concept_id = identity.get("concept_id")
            if concept_id is None:
                return {"error": "identity_required", "kind": kind, "detail": "provide concept_id"}
            return {"kind": kind, "item": {
                "concept_id": concept_id,
                "entity_type": identity.get("entity_type"),
                "entity_id": identity.get("entity_id"),
                "note": "use read(kind='observation', identity=..., filters={start,end}) for values",
            }}

        if kind == "relationship":
            rows = list_items("relationship", {
                "entity_type": identity.get("entity_type"),
                "code": identity.get("code"),
                "direction": identity.get("direction", "outgoing"),
            })
            return {"kind": kind, "item": rows}
    finally:
        session.close()
    return {"error": "unknown_kind", "kind": kind, "supported": all_kinds()}


def _resolve_entity_id(session, identity: dict[str, Any]) -> int | None:
    if identity.get("entity_id") is not None:
        return int(identity["entity_id"])
    etype = identity.get("entity_type")
    code = identity.get("code") or identity.get("entity_code")
    if etype and code:
        row = (session.query(Entity.id)
               .filter(Entity.entity_type == etype, Entity.code == str(code))
               .first())
        return row.id if row else None
    return None


def read_unified(kind: str | None, identity: dict[str, Any] | None,
                 filters: dict[str, Any] | None, scope: str | None = None) -> dict[str, Any]:
    """Read values for an observation or vertical concept kind."""
    from fd_open_data_mcp import server as srv

    identity = dict(identity or {})
    filters = dict(filters or {})
    if not kind:
        return {"error": "kind_required", "detail": "read requires kind; call capabilities first"}
    guard = _public_guard(kind)
    if guard:
        return guard
    if kind in VERTICAL_SPECS or kind in EXTRA_KINDS:
        return _special_read(kind, identity, filters)
    if kind not in ("observation",) and kind not in KIND_CONCEPTS:
        return {"error": "unsupported_read_kind", "kind": kind,
                "supported": ["observation"] + sorted(KIND_CONCEPTS)}

    session = _session()
    try:
        concept_id = identity.get("concept_id") or filters.get("concept_id")
        if concept_id is None:
            code = identity.get("code") or filters.get("code")
            if code:
                c = _resolve_concept(session, {"code": code})
                concept_id = c.id if c else None
            c = _resolve_concept(session, identity)
            if c is not None:
                concept_id = c.id
        if concept_id is None:
            return {"error": "identity_required", "kind": kind,
                    "detail": "provide identity.concept_id (or code)"}
        entity_type = identity.get("entity_type")
        entity_id = _resolve_entity_id(session, identity)
        entity_name = identity.get("entity") or filters.get("entity")
    finally:
        session.close()

    dates = filters.get("dates")
    if dates:
        return srv._legacy_read_impl(
            concept_id=concept_id, entity_type=entity_type, entity_id=entity_id,
            dates=list(dates), source=filters.get("source"),
            all_sources=bool(filters.get("all_sources", False)),
            entity=entity_name, scope=scope,
        )

    start = filters.get("start") or ""
    end = filters.get("end") or ""
    if not start or not end:
        return {"error": "filter_required", "kind": kind,
                "detail": "provide filters.start and filters.end (or filters.dates)"}
    # Normalise a single calendar day into the existing series window shape.
    if len(str(start)) == 10 and len(str(end)) == 10:
        start, end = str(start), str(end)
    return srv.read_series(
        concept_id=concept_id, entity_type=entity_type, entity_id=entity_id,
        start=str(start), end=str(end), entity=entity_name, scope=scope,
        fill_gaps=bool(filters.get("fill_gaps", False)),
        as_of_vintage=filters.get("as_of_vintage"),
    )


def discover_impl(query: str, kind: str | None = None, entity_type: str | None = None,
                  limit: int = 20, scope: str | None = None) -> dict[str, Any]:
    """Natural-language discovery (wraps the existing ``ai_search`` engine)."""
    from fd_open_data_mcp import server as srv

    result = srv.ai_search(query=query, entity_type=entity_type,
                           limit=_limit({"limit": limit}, default=20, maximum=100),
                           include_values=False, scope=scope)
    matches: list[dict[str, Any]] = []
    kinds = [kind] if kind else None
    if not kinds or "concept" in kinds:
        for c in result.get("concepts") or []:
            item = dict(c)
            item.setdefault("kind", "concept")
            if "id" in item:
                item.setdefault("identity", {"concept_id": item["id"]})
            matches.append(item)
    if not kinds or "entity" in kinds:
        for e in result.get("entities") or []:
            item = dict(e)
            item.setdefault("kind", "entity")
            matches.append(item)
    if _active_face_name() == "public":
        def _is_public(item: dict[str, Any]) -> bool:
            if item.get("kind") == "concept" or ("verified" in item or "deprecated" in item):
                return bool(item.get("verified")) and not bool(item.get("deprecated"))
            return True
        matches = [m for m in matches if _is_public(m)]
        result = {**result,
                  "concepts": [c for c in (result.get("concepts") or [])
                               if bool(c.get("verified")) and not bool(c.get("deprecated"))],
                  "entities": result.get("entities") or []}
    out = dict(result)
    out["matches"] = matches
    out["kind_filter"] = kind
    return out


def coverage_impl(kind: str | None = None, identity: dict[str, Any] | None = None,
                  filters: dict[str, Any] | None = None, scope: str | None = None) -> dict[str, Any]:
    """Coverage summary (aggregate by default; per identity when narrowed)."""
    identity = dict(identity or {})
    filters = dict(filters or {})
    if _active_face_name() == "public" and kind not in (None, "all", "concept", "observation"):
        return {"error": "not_available_on_public_face", "kind": kind,
                "detail": "coverage on the public face supports aggregate/observation only"}
    session = _session()
    try:
        if kind in (None, "all", "concept"):
            from fd_open_data_mcp.coverage.inventory import coverage_summary
            from fd_open_data_mcp.policy_tools import _observation_summary
            from fd_open_data_mcp.visibility.census import latest_census

            summary = coverage_summary(session)
            out: dict[str, Any] = {
                "kind": "all" if kind in (None, "all") else kind,
                "coverage": summary,
                "stores": latest_census(session),
            }
            if kind in (None, "all"):
                out.update(_observation_summary(session))
            return out

        if kind in ("observation",) or kind in KIND_CONCEPTS:
            concept_id = identity.get("concept_id") or filters.get("concept_id")
            if concept_id is None and identity.get("code"):
                c = _resolve_concept(session, {"code": identity["code"]})
                concept_id = c.id if c else None
            if concept_id is None:
                return {"error": "identity_required", "kind": kind, "detail": "provide concept_id"}
            q = session.query(
                func.count().label("row_count"),
                func.min(SemanticObservation.date).label("first_date"),
                func.max(SemanticObservation.date).label("latest_date"),
                func.count(SemanticObservation.source_used.distinct()).label("source_count"),
            ).filter(SemanticObservation.concept_id == int(concept_id))
            etype = identity.get("entity_type") or filters.get("entity_type")
            eid = _resolve_entity_id(session, identity) if (etype or identity.get("entity_id") is not None) else None
            if etype:
                q = q.filter(SemanticObservation.entity_type == etype)
            if eid is not None:
                q = q.filter(SemanticObservation.entity_id == eid)
            if filters.get("start"):
                q = q.filter(SemanticObservation.date >= str(filters["start"]))
            if filters.get("end"):
                q = q.filter(SemanticObservation.date <= str(filters["end"]))
            r = q.one()
            sources = [s for (s,) in session.query(SemanticObservation.source_used)
                       .filter(SemanticObservation.concept_id == int(concept_id))
                       .distinct().all()]
            return {
                "kind": kind,
                "identity": {"concept_id": concept_id, "entity_type": etype, "entity_id": eid},
                "coverage": {
                    "row_count": int(r.row_count or 0),
                    "covered": bool(r.row_count),
                    "first_date": r.first_date,
                    "latest_date": r.latest_date,
                    "source_count": int(r.source_count or 0),
                    "sources": sorted(sources),
                },
            }

        return {"error": "unsupported_coverage_kind", "kind": kind,
                "supported": ["all", "concept", "observation"] + sorted(KIND_CONCEPTS)}
    except Exception as exc:  # noqa: BLE001
        return {"error": "coverage_failed", "kind": kind, "detail": str(exc)}
    finally:
        session.close()