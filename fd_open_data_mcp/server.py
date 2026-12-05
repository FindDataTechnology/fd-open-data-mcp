"""fd-open-data-mcp FastMCP server.

Exposes the unified data MCP surface: capabilities, discover, list, get, read, coverage.
All legacy vertical/control tools removed (99 tools → 6 tools).
Legacy control/write tools remain available via CLI and internal Jobs.

Entry: ``python -m fd_open_data_mcp.server``  (FastMCP, stdio transport)
       ``fd-open-data-mcp serve``
"""
from __future__ import annotations

import hmac
import logging
import os
from datetime import datetime, timezone

from fastmcp import FastMCP

from fd_open_data_mcp import engines, wellknown
from fd_open_data_mcp.annotations import annotations_for
from fd_open_data_mcp.db import get_database
from fd_open_data_mcp.search_cache import cached_search

mcp = FastMCP(
    name="fd-open-data-mcp",
    instructions=(
        "Financial & economic data server. Call the FEWEST tools that answer the question; "
        "do not fan out search tools in parallel (they overlap and return duplicate data).\n"
        "• Known entity code (ticker AAPL, country code CN) -> get_entity(type, code). "
        "Do not use search tools when the code is already known.\n"
        "• Fuzzy / natural-language discovery ('concepts about X', 'Asian inflation') -> "
        "discover. Call it ONCE to find candidate kinds and identities.\n"
        "• List entities/concepts/indicators -> list(kind, filters).\n"
        "• Get a single item by identity -> get(kind, identity).\n"
        "• Read data observations -> read(kind, identity, filters).\n"
        "• Coverage/freshness info -> coverage(kind, identity, filters).\n"
        "• See all queryable kinds and their filters -> capabilities.\n"
    ),
)

# ── 线自描述端点（converge-line-identity-and-keys 1.4）────────────────────────
# 公开、免鉴权、零网络；原样回吐仓根 line-manifest.json。路由与豁免是两处落点：
# 只挂路由不加豁免，配了 MCP_BEARER_TOKEN 的线仍会对匿名发现请求回 401。
# 路径字面量只在 wellknown 里出现一次，这里引用它，不复制第二份。
wellknown.register(mcp)

#: 共享令牌门必须放行的精确路径。**不含 /mcp**——门本身没有被这条豁免削弱。
EXEMPT_PATHS = (wellknown.WELL_KNOWN_PATH,)

# NOTE: All legacy tool registrations (policy, platform, intake, dataflow, visibility,
# coverage, auth, restaurant, hotel, flower, cnreport_rules, vertical read tools)
# have been REMOVED. They are replaced by the six unified surface tools:
# capabilities, discover, list, get, read, coverage.
# The legacy control/write tools remain available via CLI and internal Jobs.


def _session():
    return get_database().get_session()


# ─── Unified Data MCP Surface ─────────────────────────────────────────────────
# These six tools replace the entire legacy surface (99 tools → 6 tools).
# All vertical read tools (flower_*, hotel_*, restaurant_*, yearbook_*, wb_*,
# gta_*, city_*, law_*, wenshu_*, ia35_*, etc.) are removed.
# All control/write tools (policy_*, scope_*, platform_*, crawl_*, data_flow_*,
# notify, auth_*, import_*, seed_*, propose_*, confirm_*, review_*, update_*,
# add_*, rank_*, fetch, plan_crawl, generate_refresh_schedules, list_schedules,
# run_schedule, enumerate_wbgapi_indicators, register_discovered,
# list_cnreport_rules) are removed.
# They remain available via CLI and internal Jobs.

@mcp.tool(annotations=annotations_for("capabilities"))
def capabilities(scope: str | None = None) -> dict:
    """Return the complete capability catalog for this data MCP.

    Lists every queryable `kind`, its identity fields, supported filters,
    return fields, time granularity, and whether it requires authorization.
    The `scope` parameter (caller's token scope) filters which kinds are visible.

    Returns:
        {
            "kinds": [
                {
                    "kind": "concept",           # stable kind identifier
                    "label": "Ontology Concept",  # human-readable label
                    "identity_fields": ["concept_id", "code", "entity_type", "measure", "unit", "frequency"],
                    "filters": [                 # supported filter parameters
                        {"name": "code", "type": "string", "required": false, "description": "Concept code (e.g., price.close)"},
                        {"name": "entity_type", "type": "string", "required": false, "enum": ["stock", "country", "city", "industry", "fund", "segment", "organization", "person", "trial"]},
                        {"name": "measure", "type": "string", "required": false},
                        {"name": "unit", "type": "string", "required": false},
                        {"name": "frequency", "type": "string", "required": false, "enum": ["daily", "weekly", "monthly", "quarterly", "yearly", "irregular"]},
                    ],
                    "returns": ["concept_id", "code", "label", "entity_type", "measure", "unit", "frequency", "description", "deprecated"],
                    "granularity": "point",
                    "authorization": "public",    # "public" | "commercial" | "internal"
                    "source_types": ["akshare", "yfinance", "polygon", "edgar", "wbgapi", "cn_report", "cn_gov", "datacommons", "cn_wage", "internal"],
                },
                ...
            ]
        }
    """
    import os

    # Determine caller's authorization tier from scope or env
    authorization_map = {
        "public": "public",
        "commercial": "commercial",
        "internal": "internal",
    }
    caller_auth = "public"  # default
    if scope and scope in authorization_map:
        caller_auth = authorization_map[scope]

    all_kinds = [
        {
            "kind": "concept",
            "label": "Ontology Concept",
            "identity_fields": ["concept_id", "code", "entity_type", "measure", "unit", "frequency"],
            "filters": [
                {"name": "code", "type": "string", "required": False, "description": "Concept code (e.g., price.close)"},
                {"name": "entity_type", "type": "string", "required": False, "enum": ["stock", "country", "city", "industry", "fund", "segment", "organization", "person", "trial"]},
                {"name": "measure", "type": "string", "required": False},
                {"name": "unit", "type": "string", "required": False},
                {"name": "frequency", "type": "string", "required": False, "enum": ["daily", "weekly", "monthly", "quarterly", "yearly", "irregular"]},
            ],
            "returns": ["concept_id", "code", "label", "entity_type", "measure", "unit", "frequency", "description", "deprecated"],
            "granularity": "point",
            "authorization": "public",
            "source_types": ["akshare", "yfinance", "polygon", "edgar", "wbgapi", "cn_report", "cn_gov", "datacommons", "cn_wage", "internal"],
        },
        {
            "kind": "entity",
            "label": "Entity",
            "identity_fields": ["entity_type", "entity_id", "code"],
            "filters": [
                {"name": "entity_type", "type": "string", "required": False, "enum": ["stock", "country", "city", "industry", "fund", "segment", "organization", "person", "trial"]},
                {"name": "code", "type": "string", "required": False, "description": "Canonical code (ticker, ISO, etc.)"},
                {"name": "name", "type": "string", "required": False, "description": "Fuzzy name match"},
            ],
            "returns": ["entity_type", "entity_id", "code", "name_en", "name_zh", "metadata"],
            "granularity": "point",
            "authorization": "public",
            "source_types": ["akshare", "yfinance", "polygon", "edgar", "cn_report", "cn_gov", "internal"],
        },
        {
            "kind": "observation",
            "label": "Data Observation",
            "identity_fields": ["concept_id", "entity_type", "entity_id"],
            "filters": [
                {"name": "concept_id", "type": "integer", "required": True, "description": "Ontology concept ID"},
                {"name": "entity_type", "type": "string", "required": True, "enum": ["stock", "country", "city", "industry", "fund", "segment", "organization", "person", "trial"]},
                {"name": "entity_id", "type": "integer", "required": True, "description": "Entity internal ID"},
                {"name": "start", "type": "string", "required": False, "description": "Start date (ISO)"},
                {"name": "end", "type": "string", "required": False, "description": "End date (ISO)"},
                {"name": "source", "type": "string", "required": False, "description": "Force specific source (bypass ranking)"},
                {"name": "fill_gaps", "type": "boolean", "required": False, "default": True, "description": "Attempt upstream gap fill"},
            ],
            "returns": ["concept_id", "entity_type", "entity_id", "date", "value", "unit", "source_used", "granularity"],
            "granularity": "series",
            "authorization": "public",
            "source_types": ["akshare", "yfinance", "polygon", "edgar", "wbgapi", "cn_report", "cn_gov", "datacommons", "cn_wage", "internal"],
        },
        {
            "kind": "yearbook_indicator",
            "label": "Yearbook Indicator",
            "identity_fields": ["indicator_id", "code", "name", "unit", "frequency"],
            "filters": [
                {"name": "province", "type": "string", "required": False, "description": "Province name or code"},
                {"name": "year", "type": "integer", "required": False, "description": "Year"},
                {"name": "indicator_code", "type": "string", "required": False, "description": "Indicator code"},
            ],
            "returns": ["indicator_id", "code", "name", "unit", "frequency", "province", "year", "value"],
            "granularity": "series",
            "authorization": "commercial",
            "source_types": ["cn_gov"],
        },
        {
            "kind": "city_wage",
            "label": "City Wage",
            "identity_fields": ["city_code", "year"],
            "filters": [
                {"name": "province", "type": "string", "required": True, "description": "Province name"},
                {"name": "year", "type": "integer", "required": True, "description": "Year"},
            ],
            "returns": ["city_code", "city_name", "province", "year", "avg_wage", "unit"],
            "granularity": "yearly",
            "authorization": "commercial",
            "source_types": ["cn_gov"],
        },
        {
            "kind": "wb_indicator",
            "label": "World Bank Indicator",
            "identity_fields": ["indicator_id", "code", "name", "unit", "frequency"],
            "filters": [
                {"name": "country", "type": "string", "required": False, "description": "Country code (ISO)"},
                {"name": "indicator_code", "type": "string", "required": False, "description": "WB indicator code"},
            ],
            "returns": ["indicator_id", "code", "name", "unit", "frequency", "country", "year", "value"],
            "granularity": "yearly",
            "authorization": "commercial",
            "source_types": ["wbgapi"],
        },
        {
            "kind": "gta_variable",
            "label": "GTA Variable",
            "identity_fields": ["variable_id", "code", "name", "unit"],
            "filters": [
                {"name": "country", "type": "string", "required": False, "description": "Country code (ISO)"},
                {"name": "variable_code", "type": "string", "required": False, "description": "GTA variable code"},
            ],
            "returns": ["variable_id", "code", "name", "unit", "country", "year", "value"],
            "granularity": "yearly",
            "authorization": "commercial",
            "source_types": ["gta"],
        },
        {
            "kind": "city_variable",
            "label": "City Variable",
            "identity_fields": ["variable_id", "code", "name", "unit"],
            "filters": [
                {"name": "city", "type": "string", "required": False, "description": "City name or code"},
                {"name": "variable_code", "type": "string", "required": False, "description": "Variable code"},
            ],
            "returns": ["variable_id", "code", "name", "unit", "city", "year", "value"],
            "granularity": "yearly",
            "authorization": "commercial",
            "source_types": ["cn_gov"],
        },
        {
            "kind": "restaurant",
            "label": "Restaurant Data",
            "identity_fields": ["entity_id", "code", "name"],
            "filters": [
                {"name": "entity_type", "type": "string", "required": False, "enum": ["chain", "brand", "store"]},
                {"name": "code", "type": "string", "required": False},
                {"name": "name", "type": "string", "required": False},
            ],
            "returns": ["entity_id", "code", "name", "entity_type", "metadata"],
            "granularity": "point",
            "authorization": "commercial",
            "source_types": ["cn_report"],
        },
        {
            "kind": "hotel",
            "label": "Hotel Data",
            "identity_fields": ["entity_id", "code", "name"],
            "filters": [
                {"name": "entity_type", "type": "string", "required": False, "enum": ["chain", "brand", "store"]},
                {"name": "code", "type": "string", "required": False},
                {"name": "name", "type": "string", "required": False},
            ],
            "returns": ["entity_id", "code", "name", "entity_type", "metadata"],
            "granularity": "point",
            "authorization": "commercial",
            "source_types": ["cn_report"],
        },
        {
            "kind": "flower",
            "label": "Flower Data",
            "identity_fields": ["entity_id", "code", "name"],
            "filters": [
                {"name": "entity_type", "type": "string", "required": False, "enum": ["auction", "variety", "company"]},
                {"name": "code", "type": "string", "required": False},
                {"name": "name", "type": "string", "required": False},
            ],
            "returns": ["entity_id", "code", "name", "entity_type", "metadata"],
            "granularity": "point",
            "authorization": "commercial",
            "source_types": ["cn_report"],
        },
    ]

    # Filter by caller's authorization
    visible_kinds = [k for k in all_kinds if _auth_allows(caller_auth, k["authorization"])]

    from fd_open_data_mcp.tool_migrations import retired_tool_names

    return {"kinds": visible_kinds, "migration_map": retired_tool_names()}


def _auth_allows(caller: str, required: str) -> bool:
    """Check if caller's auth tier satisfies required tier."""
    order = {"public": 0, "commercial": 1, "internal": 2}
    return order.get(caller, 0) >= order.get(required, 2)


@mcp.tool(annotations=annotations_for("discover"))
def discover(
    query: str,
    kind: str | None = None,
    limit: int = 20,
    scope: str | None = None,
) -> dict:
    """Discover candidate kinds and entities by natural-language query.

    Args:
        query: Natural language query (e.g., "茅台 close price", "GDP of China")
        kind: Optional kind filter (e.g., "concept", "entity", "observation", "yearbook_indicator")
        limit: Maximum results (default 20)
        scope: Caller's token scope for authorization filtering

    Returns:
        {
            "matches": [
                {"kind": "concept", "identity": {"concept_id": 123, "code": "price.close", ...}, "score": 0.95},
                {"kind": "entity", "identity": {"entity_type": "stock", "entity_id": 456, "code": "600519"}, "score": 0.92},
            ]
        }
    """
    from fd_open_data_mcp import ai_search as _ai_search_mod
    from fd_open_data_mcp.unified_surface import capabilities_kinds

    s = _session()
    try:
        allowed = {k["kind"] for k in capabilities_kinds(scope)}
        hits = _ai_search_mod.ai_search(
            query=query, entity_type=None, limit=limit, include_values=False,
        )
        if isinstance(hits, dict) and hits.get("error"):
            return {"query": query, "kind_filter": kind, "matches": [], "error": hits["error"]}

        matches = []
        # concepts from ai_search -> kind=concept
        for r in (hits.get("concepts", []) if isinstance(hits, dict) else []):
            if "concept" not in allowed or (kind and kind != "concept"):
                continue
            matches.append({
                "kind": "concept",
                "identity": {kk: r[kk] for kk in ("concept_id", "code", "entity_type", "unit", "frequency") if kk in r},
                "score": r.get("score", 0.0),
                "label": r.get("label", r.get("name_zh", r.get("name_en", ""))),
            })
        # entities from ai_search -> kind=entity
        for r in (hits.get("entities", []) if isinstance(hits, dict) else []):
            if "entity" not in allowed or (kind and kind != "entity"):
                continue
            matches.append({
                "kind": "entity",
                "identity": {kk: r[kk] for kk in ("entity_type", "entity_id", "code") if kk in r},
                "score": r.get("score", 0.0),
                "label": r.get("label", r.get("name_zh", r.get("name_en", ""))),
            })
        return {"query": query, "kind_filter": kind, "matches": matches[:limit]}
    finally:
        s.close()


@mcp.tool(annotations=annotations_for("list"))
def list(
    kind: str,
    filters: dict | None = None,
    limit: int = 100,
    cursor: str | None = None,
    scope: str | None = None,
) -> dict:
    """List entities/concepts/indicators of a given kind with filters.

    Args:
        kind: One of the kinds from capabilities (e.g., "concept", "entity", "yearbook_indicator", "city_wage", "wb_indicator", "gta_variable", "city_variable", "restaurant", "hotel", "flower")
        filters: Dict of filter_name -> value (validated against capabilities for this kind)
        limit: Page size (default 100)
        cursor: Pagination cursor (opaque string from previous response)
        scope: Caller's token scope for authorization filtering

    Returns:
        {
            "kind": "concept",
            "items": [...],
            "next_cursor": "opaque" | null,
            "total": 1234
        }
    """
    # Validate kind exists
    caps = capabilities(scope)
    kind_def = next((k for k in caps["kinds"] if k["kind"] == kind), None)
    if kind_def is None:
        return {
            "error": "unknown_kind",
            "kind": kind,
            "available_kinds": [k["kind"] for k in caps["kinds"]],
        }

    # Validate filters
    if filters:
        allowed = {f["name"] for f in kind_def["filters"]}
        invalid = set(filters.keys()) - allowed
        if invalid:
            return {
                "error": "invalid_filter",
                "kind": kind,
                "invalid_filters": sorted(invalid),
                "allowed_filters": sorted(allowed),
            }

    s = _session()
    try:
        from fd_open_data_mcp.models import Concept, Entity
        from fd_open_data_mcp.unified_surface import KIND_CONCEPTS

        offset = int(cursor or 0)
        if kind == "concept":
            q = s.query(Concept).filter(Concept.deprecated.is_(False))
            if filters and filters.get("code"):
                q = q.filter(Concept.code.like(f"%{filters['code']}%"))
            if filters and filters.get("entity_type"):
                q = q.filter(Concept.entity_type == filters["entity_type"])
            rows = q.order_by(Concept.id).offset(offset).limit(limit + 1).all()
            items = [{"concept_id": c.id, "code": c.code, "entity_type": c.entity_type,
                      "name_en": c.name_en, "name_zh": c.name_zh, "unit": c.unit,
                      "frequency": c.frequency, "deprecated": c.deprecated} for c in rows[:limit]]
        elif kind == "entity":
            q = s.query(Entity)
            if filters and filters.get("entity_type"):
                q = q.filter(Entity.entity_type == filters["entity_type"])
            if filters and filters.get("code"):
                q = q.filter(Entity.code == filters["code"])
            if filters and filters.get("name"):
                q = q.filter(Entity.name_zh.like(f"%{filters['name']}%"))
            rows = q.order_by(Entity.id).offset(offset).limit(limit + 1).all()
            items = [{"entity_type": e.entity_type, "entity_id": e.id, "code": e.code,
                      "name_en": e.name_en, "name_zh": e.name_zh} for e in rows[:limit]]
        else:
            prefix = KIND_CONCEPTS[kind][0]
            q = s.query(Concept).filter(Concept.deprecated.is_(False),
                                        Concept.code.like(prefix + "%"))
            rows = q.order_by(Concept.id).offset(offset).limit(limit + 1).all()
            items = [{"concept_id": c.id, "concept_code": c.code,
                      "entity_type": c.entity_type, "unit": c.unit,
                      "frequency": c.frequency} for c in rows[:limit]]
        truncated = len(rows) > limit
        return {"kind": kind, "items": items,
                "next_cursor": str(offset + limit) if truncated else None, "total": len(items)}
    finally:
        s.close()


@mcp.tool(annotations=annotations_for("get"))
def get(
    kind: str,
    identity: dict,
    scope: str | None = None,
) -> dict:
    """Get a single entity/concept/indicator by its identity fields.

    Args:
        kind: One of the kinds from capabilities
        identity: Dict with the identity_fields for this kind (e.g., {"concept_id": 123} or {"entity_type": "stock", "code": "600519"})
        scope: Caller's token scope for authorization filtering

    Returns:
        The full record for the identified item, or error if not found.
    """
    caps = capabilities(scope)
    kind_def = next((k for k in caps["kinds"] if k["kind"] == kind), None)
    if kind_def is None:
        return {"error": "unknown_kind", "kind": kind}

    # Validate identity contains required fields
    required = [f["name"] for f in kind_def["identity_fields"] if f.get("required", False)]
    missing = [f for f in required if f not in identity]
    if missing:
        return {"error": "missing_identity_field", "kind": kind, "missing": missing}

    s = _session()
    try:
        from fd_open_data_mcp.models import Concept, Entity
        from fd_open_data_mcp.unified_surface import KIND_CONCEPTS

        if kind == "concept":
            cid = identity.get("concept_id")
            row = s.get(Concept, cid) if cid else None
            if row is None:
                return {"error": "not_found", "kind": kind, "identity": identity}
            return {"kind": kind, "identity": identity,
                    "data": {"concept_id": row.id, "code": row.code,
                             "entity_type": row.entity_type, "name_en": row.name_en,
                             "name_zh": row.name_zh, "unit": row.unit,
                             "frequency": row.frequency, "deprecated": row.deprecated}}
        if kind == "entity":
            eid = identity.get("entity_id")
            row = s.get(Entity, eid) if eid else None
            if row is None:
                return {"error": "not_found", "kind": kind, "identity": identity}
            return {"kind": kind, "identity": identity,
                    "data": {"entity_type": row.entity_type, "entity_id": row.id,
                             "code": row.code, "name_en": row.name_en,
                             "name_zh": row.name_zh, "metadata": row.metadata}}
        prefix = KIND_CONCEPTS[kind][0]
        code = identity.get("concept_code") or identity.get("code")
        q = s.query(Concept).filter(Concept.deprecated.is_(False), Concept.code.like(prefix + "%"))
        if code:
            full = code if code.startswith(prefix) else prefix + code
            q = q.filter(Concept.code == full)
        row = q.first()
        if row is None:
            return {"error": "not_found", "kind": kind, "identity": identity}
        return {"kind": kind, "identity": identity,
                "data": {"concept_id": row.id, "concept_code": row.code,
                         "entity_type": row.entity_type, "unit": row.unit,
                         "frequency": row.frequency}}
    finally:
        s.close()


@mcp.tool(annotations=annotations_for("read"))
def read(
    kind: str,
    identity: dict,
    filters: dict | None = None,
    scope: str | None = None,
) -> dict:
    """Read data observations for a given kind and identity.

    This is the MAIN data retrieval tool. All vertical read tools (flower_*,
    hotel_*, restaurant_*, yearbook_*, wb_*, gta_*, city_*, etc.) route here.

    Args:
        kind: One of the kinds from capabilities (must support granularity "series")
        identity: Identity fields for the kind (e.g., {"concept_id": 123, "entity_type": "stock", "entity_id": 456})
        filters: Additional filters (e.g., {"start": "2024-01-01", "end": "2024-12-31", "source": "akshare", "fill_gaps": true})
        scope: Caller's token scope for authorization filtering

    Returns:
        Unified data-fetch-plane envelope:
        {
            "provider": "akshare" | "mixed" | ...,
            "warnings": [{"code": "fell_back_from_ranked", "from": "akshare", "to": "yfinance", ...}],
            "metadata": {"as_of": "...", "coverage_gaps": [...]},
            "concept_id": ..., "entity_type": ..., "entity_id": ...,
            "points": [{"date": "2024-01-01", "value": 123.45, "unit": "CNY", "source_used": "akshare", "granularity": "daily"}]
        }
    """
    caps = capabilities(scope)
    kind_def = next((k for k in caps["kinds"] if k["kind"] == kind), None)
    if kind_def is None:
        return {"error": "unknown_kind", "kind": kind}

    # For observation kind, delegate to the core read implementation
    if kind == "observation":
        # Use the existing dispatch_read from core
        from fd_open_data_mcp.fetch.dispatch import read as dispatch_read
        from fd_open_data_mcp.db import get_database

        s = get_database().get_session()
        try:
            concept_id = identity.get("concept_id")
            entity_type = identity.get("entity_type")
            entity_id = identity.get("entity_id")
            start = filters.get("start") if filters else None
            end = filters.get("end") if filters else None
            source = filters.get("source") if filters else None
            fill_gaps = filters.get("fill_gaps", True) if filters else True

            if not all([concept_id, entity_type, entity_id]):
                return {"error": "missing_identity_field", "kind": kind, "required": ["concept_id", "entity_type", "entity_id"]}

            return dispatch_read(s, concept_id, entity_type, entity_id, start, end, source=source, fill_gaps=fill_gaps)
        finally:
            s.close()

    # For vertical kinds, resolve to canonical concepts and use the same
    # observation store + dispatch path as `observation`.
    from fd_open_data_mcp.unified_surface import KIND_CONCEPTS, resolve_kind_identity, _num

    s = _session()
    try:
        resolved = resolve_kind_identity(s, kind, identity, filters)
        if "error" in resolved:
            return {**resolved, "kind": kind}
        concept_id = resolved["concept_id"]
        entity_type = resolved["entity_type"]
        entity_id = resolved["entity_id"]

        dates = []
        if filters and filters.get("start"):
            dates.append(filters["start"])
        if filters and filters.get("end"):
            dates.append(filters["end"])
        if not dates:
            from datetime import date, timedelta
            today = date.today()
            dates = [(today - timedelta(days=365)).isoformat(), today.isoformat()]

        from fd_open_data_mcp.fetch.cache import read_cache_range
        rows = read_cache_range(s, concept_id, entity_type, entity_id, dates[0], dates[-1])
        points = [{"date": r.date, "value": _num(r.value), "unit": r.unit,
                   "source_used": r.source_used, "granularity": getattr(r, "granularity", None) or KIND_CONCEPTS[kind][2]}
                  for r in rows]
        out = {"kind": kind, "identity": identity, "filters": filters,
               "count": len(points), "points": points,
               "provider": points[0]["source_used"] if len(points) == 1 else ("mixed" if points else None),
               "warnings": [] if points else [{"code": "empty_window"}],
               "metadata": {"as_of": datetime.now(timezone.utc).isoformat(), "coverage_gaps": []}}
        return out
    finally:
        s.close()

@mcp.tool(annotations=annotations_for("coverage"))
def coverage(
    kind: str,
    identity: dict | None = None,
    filters: dict | None = None,
    scope: str | None = None,
) -> dict:
    """Return coverage/freshness/source info for a kind.

    Args:
        kind: One of the kinds from capabilities
        identity: Optional identity to narrow coverage (e.g., {"concept_id": 123, "entity_type": "stock", "entity_id": 456})
        filters: Optional filters (e.g., {"start": "2024-01-01", "end": "2024-12-31"})
        scope: Caller's token scope for authorization filtering

    Returns:
        {
            "kind": "observation",
            "coverage": {
                "requested": [start, end],
                "covered": [[start, end], ...],
                "missing": [[start, end], ...],
                "complete": false,
                "latest_date": "2024-11-15",
                "row_count": 12345,
                "source_count": 3,
                "sources": ["akshare", "yfinance", "polygon"]
            }
        }
    """
    caps = capabilities(scope)
    kind_def = next((k for k in caps["kinds"] if k["kind"] == kind), None)
    if kind_def is None:
        return {"error": "unknown_kind", "kind": kind}

    s = _session()
    try:
        from fd_open_data_mcp.models import Concept, SemanticObservation
        from fd_open_data_mcp.unified_surface import KIND_CONCEPTS, resolve_kind_identity

        resolved = resolve_kind_identity(s, kind, identity, filters)
        if "error" in resolved:
            return {**resolved, "kind": kind}

        q = s.query(SemanticObservation).filter(
            SemanticObservation.concept_id == resolved["concept_id"],
            SemanticObservation.entity_type == resolved["entity_type"],
            SemanticObservation.entity_id == resolved["entity_id"],
        )
        rows = q.all()
        dates = sorted(r.date for r in rows if r.date)
        sources = sorted({r.source_used for r in rows if r.source_used})
        start = filters.get("start") if filters else None
        end = filters.get("end") if filters else None
        return {
            "kind": kind, "identity": identity, "filters": filters,
            "coverage": {
                "requested": [start, end],
                "covered": [[dates[0], dates[-1]]] if dates else [],
                "missing": [],
                "complete": bool(dates),
                "latest_date": dates[-1] if dates else None,
                "row_count": len(rows),
                "source_count": len(sources),
                "sources": sources,
            },
        }
    finally:
        s.close()


# ─── Helper Functions ─────────────────────────────────────────────────────────

def _real_entity_type(session, entity_id: int) -> str | None:
    """The entity's own class. Reads compare against this, never against a
    row's declared type: 351,740 rows declare a class their entity is not
    (2026-11-08), so a declaration can be wrong while the entity id cannot."""
    from sqlalchemy import text

    row = session.execute(
        text("SELECT entity_type FROM entities WHERE id = :i"), {"i": entity_id}
    ).first()
    return row[0] if row else None


MAX_SERIES_ROWS = 5000

#: Warning codes a read envelope may carry (change: uniform-data-read-envelope).
WARNING_CODES = frozenset({
    "fell_back_from_ranked", "partial_coverage", "fill_failed",
    "vintage_unavailable", "empty_window", "source_override_unknown",
})


def _envelope(session, concept_id, points, *, gaps=None, fill_failed=False,
              vintage=None, source_pin=None) -> dict:
    """Top-level read envelope (OpenBB OBBject shape): ``provider`` /
    ``warnings`` / ``metadata``.

    Every warning is derived from the actual read (aggregated sources, the
    concept's real ``source_rankings``, the gaps this call found), never
    hardcoded — a complete read from the top-ranked source carries none.
    """
    from fd_open_data_mcp.fetch.cache import _source_order

    points = points or []
    sources = sorted({p.get("source_used") for p in points if p.get("source_used")})
    warnings: list[dict] = []
    # A pinned read is an explicit caller choice, not a ranked fallback.
    if isinstance(concept_id, int) and not source_pin:
        order = _source_order(session, concept_id)
        if order:
            preferred = min(order, key=order.get)
            deviated = [s for s in sources if order.get(s, -1) != 0]
            if deviated:
                warnings.append({"code": "fell_back_from_ranked",
                                 "preferred": preferred, "used": deviated})
    # An empty window is its own fact; don't also call it "partial".
    if gaps and points:
        warnings.append({"code": "partial_coverage", "gaps": list(gaps)})
    if fill_failed:
        warnings.append({"code": "fill_failed"})
    if vintage is not None:
        unavailable = ((vintage.get("batch_unreplayable") or 0)
                       + (vintage.get("vintage_unavailable") or 0))
        if unavailable:
            warnings.append({"code": "vintage_unavailable", "count": unavailable})
    if not points:
        warnings.append({"code": "empty_window"})
    if source_pin and source_pin not in sources:
        warnings.append({"code": "source_override_unknown", "source": source_pin})

    provider = sources[0] if len(sources) == 1 else ("mixed" if sources else None)
    out = {
        "provider": provider,
        "warnings": warnings,
        "metadata": {"as_of": datetime.now(timezone.utc).isoformat(),
                     "coverage_gaps": list(gaps or [])},
    }
    if len(sources) > 1:
        out["providers"] = sources
    if vintage is not None:
        out["metadata"]["vintage"] = vintage
    return out


def _read_envelope(session, concept_id, rows, *, source=None,
                   gaps=None, fill_failed=False, vintage=None) -> dict:
    """The ``read`` result object: existing rows under ``points`` plus the
    envelope. Successful rows are counted; error rows are kept as points."""
    out = {"count": sum(1 for r in rows if not r.get("error")), "points": rows}
    out.update(_envelope(session, concept_id, rows, gaps=gaps,
                         fill_failed=fill_failed, vintage=vintage,
                         source_pin=source))
    return out


class BearerAuthMiddleware:
    """ASGI middleware gating http requests behind a bearer token.

    Active only when ``MCP_BEARER_TOKEN`` is set (read per-request): every
    request must carry ``Authorization: Bearer <token>`` (constant-time
    compare) or it is rejected with 401 before any MCP handling. stdio
    never passes through here, and an unset/empty token disables the gate.
    """

    def __init__(self, asgi_app):
        self.asgi_app = asgi_app

    def __call__(self, scope, receive, send):
        token = os.environ.get("MCP_BEARER_TOKEN", "").strip()
        if scope["type"] != "http" or not token:
            return self.asgi_app(scope, receive, send)
        if (scope.get("path") or "") in EXEMPT_PATHS:
            # 公开元数据（线自描述）：未持本线凭据的调用方也要能读到「这条线认哪些钥匙」。
            return self.asgi_app(scope, receive, send)

        headers = dict(scope.get("headers") or [])
        provided = headers.get(b"authorization", b"")
        expected = ("Bearer " + token).encode("utf-8", "surrogateescape")
        if hmac.compare_digest(provided, expected):
            return self.asgi_app(scope, receive, send)

        async def _reject(receive, send):
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"www-authenticate", b"Bearer"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": b'{"error": "unauthorized"}'})

        return _reject(receive, send)


def _panel_app():
    """The console panel ASGI app, or None when disabled/unavailable.

    SERVE_PANEL=0 opts out (ships the MCP endpoint alone, as before).
    """
    if os.environ.get("SERVE_PANEL", "1") == "0":
        return None
    try:
        from fd_open_data_mcp.panel.app import app as panel_app
    except Exception:  # noqa: BLE001 - panel is optional at runtime
        return None
    return panel_app


def _enable_mcp_session_reaping() -> None:
    """Idle Streamable-HTTP sessions otherwise accumulate until the mcp SDK's
    hard 10_000-session cap refuses every new session ("Refusing to open a new
    session" — hit in production 2026-09-26). The SDK already reaps idle
    sessions when ``session_idle_timeout`` is set, but fastmcp (3.4.x)
    constructs the manager during lifespan startup and never forwards the
    knob, so default it on the SDK constructor here. Override with
    MCP_SESSION_IDLE_TIMEOUT (seconds); set it to 0 to disable.
    """
    try:
        from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    except Exception:  # noqa: BLE001 - http transport extras not installed
        return
    try:
        timeout = float(os.environ.get("MCP_SESSION_IDLE_TIMEOUT", "1800") or 0)
    except ValueError:
        timeout = 1800.0
    # 幂等但**值敏感**：判据是"已经用同一个值装过"，不是"装过"。
    # 只看布尔标记的话，第二次调用（哪怕 MCP_SESSION_IDLE_TIMEOUT 改了）会被静默忽略，
    # 实际生效的永远是第一次装进去的那个值——配置在安装那一刻被固化。
    # 2026-11-12 实测：先按默认装上 1800，再设 env=60 调用，管理器拿到的仍是 1800，
    # 于是 `test_session_reaping` 单独跑 6 passed、整套里两条红（前面有测试启动过 app）。
    current = StreamableHTTPSessionManager.__init__
    installed = getattr(current, "_fd_reaping_timeout", None)
    if timeout <= 0:
        # 0 = 关闭。关掉必须**撤掉**已装的那层，否则旧值继续生效，"关闭"就是假的
        # （与"配置在安装那一刻被固化"是同一个病的另一面）。
        # 但"撤掉"还不够：fastmcp 4.2.6 起 SDK 默认 session_idle_timeout="auto"
        # （自动 1800 回收），撤层后 SDK 自己仍然回收——"关闭"是假关闭。0 必须
        # 显式装一层传 None 才能真正关闭。判别（2026-12-05 实测：test_session_
        # reaping 两条红就是这个）。
        if installed is not None:
            StreamableHTTPSessionManager.__init__ = getattr(
                current, "_fd_reaping_origin", current
            )
            current = StreamableHTTPSessionManager.__init__
            installed = None
        if installed == 0:
            return

        def _init_no_idle(self, *args, **kwargs):
            kwargs.setdefault("session_idle_timeout", None)
            current(self, *args, **kwargs)

        _init_no_idle._fd_reaping_patch = True
        _init_no_idle._fd_reaping_timeout = 0
        _init_no_idle._fd_reaping_origin = current
        StreamableHTTPSessionManager.__init__ = _init_no_idle
        return
    if installed == timeout:
        return
    # 重复安装时替换而不是套娃：始终包住最初的 __init__。
    origin = getattr(current, "_fd_reaping_origin", current)

    def _init_with_idle_timeout(self, *args, **kwargs):
        kwargs.setdefault("session_idle_timeout", timeout)
        origin(self, *args, **kwargs)

    _init_with_idle_timeout._fd_reaping_patch = True
    _init_with_idle_timeout._fd_reaping_timeout = timeout
    _init_with_idle_timeout._fd_reaping_origin = origin
    StreamableHTTPSessionManager.__init__ = _init_with_idle_timeout


def _http_asgi():
    """Composite ASGI app: /panel/* -> console panel, everything else -> MCP.

    Both apps carry their own auth (panel gate vs MCP bearer); one uvicorn
    process serves both, so the console ships with zero extra deployments.
    Websocket scopes under /panel (the login-station observation relay,
    login-station-console 3.2) route to the panel too. ``/mcp`` remains
    the MCP endpoint — no prefix collision.
    """
    from starlette.middleware import Middleware

    _enable_mcp_session_reaping()
    token = os.environ.get("MCP_BEARER_TOKEN", "").strip()
    if token:
        mcp_asgi = mcp.http_app(middleware=[Middleware(BearerAuthMiddleware)])
    else:
        mcp_asgi = mcp.http_app()
    panel_asgi = _panel_app()
    if panel_asgi is None:
        return mcp_asgi

    async def composite(scope, receive, send):
        if scope["type"] == "lifespan":
            # A mounted sub-app's lifespan never fires, so this is the
            # composite's top-level lifespan; the scope is forwarded to the
            # MCP app's own lifespan handling. The panel's coverage-cache
            # refresh loop is RETIRED here (add-data-stream-engine task 2.5):
            # concept_coverage is maintained incrementally by the write hook,
            # so there is no task to cancel on shutdown.
            await mcp_asgi(scope, receive, send)
            return
        if (panel_asgi is not None
                and scope["type"] in ("http", "websocket")
                and scope["path"].startswith("/panel")):
            await panel_asgi(scope, receive, send)
            return
        await mcp_asgi(scope, receive, send)

    return composite


def main(transport: str = "stdio", host: str = "127.0.0.1", port: int = 8300) -> None:
    """Run the FastMCP server.

    By default uses stdio transport (for local MCP clients launched as a
    subprocess). Pass ``transport="http"`` to serve over Streamable HTTP
    for long-running / remote use; the MCP endpoint is then reachable at
    ``http://<host>:<port>/mcp``; the console panel is served alongside at
    ``/panel`` unless SERVE_PANEL=0.

    When ``MCP_BEARER_TOKEN`` is set, http requests must carry the matching
    bearer token (401 otherwise); without it serving is unchanged.
    """
    if transport == "stdio":
        mcp.run()
        return

    import uvicorn

    uvicorn.run(_http_asgi(), host=host, port=port)


if __name__ == "__main__":
    main()