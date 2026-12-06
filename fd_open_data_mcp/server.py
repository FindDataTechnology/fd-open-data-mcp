"""fd-open-data-mcp FastMCP server.

Exposes the ontology tools across six capabilities: catalog import, semantic
layer, entity identity, source ranking, concept-fetch, and scheduled refresh.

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
        "ai_search. It is the superset of semantic_search / semantic_search_entities / "
        "semantic_search_unified (concepts + entities + cached values). Call it ONCE; do not "
        "also call the other three in parallel.\n"
        "• Read data for a kind+identity -> read(kind, identity, filters).\n"
        "• See every queryable kind and its filters -> capabilities."
    ),
)

#: Internal MCP surface: control-plane / ops tools (policy, platform, auth,
#: dataflow, intake, vertical reads). Per unified-data-mcp these are NOT on the
#: public six-tool data surface — they live here so their tests and the CLI can
#: still exercise them, without polluting the data-facing `mcp`.
internal_mcp = FastMCP(name="fd-open-data-mcp-internal")

# ── 线自描述端点（converge-line-identity-and-keys 1.4）────────────────────────
# 公开、免鉴权、零网络；原样回吐仓根 line-manifest.json。路由与豁免是两处落点：
# 只挂路由不加豁免，配了 MCP_BEARER_TOKEN 的线仍会对匿名发现请求回 401。
# 路径字面量只在 wellknown 里出现一次，这里引用它，不复制第二份。
wellknown.register(mcp)

#: 共享令牌门必须放行的精确路径。**不含 /mcp**——门本身没有被这条豁免削弱。
EXEMPT_PATHS = (wellknown.WELL_KNOWN_PATH,)

# ── Unified surface only (unified-data-mcp) ──────────────────────────────
# 控制面/垂类/策略/scope/认证工具不进数据面 `mcp`：六工具（capabilities /
# discover / list / get / read / coverage）是唯一对外数据面。这些工具挂到
# `internal_mcp`（ops/CLI/测试用），不污染数据面。

from fd_open_data_mcp.policy_tools import register_policy_tools
from fd_open_data_mcp.platform_tools import register_platform_tools
from fd_open_data_mcp.intake_tools import register_crawl_intake_tools
from fd_open_data_mcp.dataflow_tools import register_dataflow_tools
from fd_open_data_mcp.visibility_tools import register_visibility_tools
from fd_open_data_mcp.coverage_tools import register_coverage_tools
from fd_open_data_mcp.auth_tools import register_auth_tools
from fd_open_data_mcp.hotel_tools import register_hotel_tools
from fd_open_data_mcp.restaurant_tools import register_restaurant_tools
from fd_open_data_mcp.flower_tools import register_flower_tools

register_policy_tools(internal_mcp)
register_platform_tools(internal_mcp)
register_crawl_intake_tools(internal_mcp)
register_dataflow_tools(internal_mcp)
register_visibility_tools(internal_mcp)
register_coverage_tools(internal_mcp)
register_auth_tools(internal_mcp)
register_restaurant_tools(internal_mcp)
register_hotel_tools(internal_mcp)
register_flower_tools(internal_mcp)


def _session():
    return get_database().get_session()


# ─── Catalog ────────────────────────────────────────────────────────────────
def import_catalog(provider: str | None = None) -> dict:
    """Import one (by name) or all fd-* provider registries into the catalog."""
    from fd_open_data_mcp.catalog.importer import import_all, import_provider

    if provider:
        return import_provider(provider)
    return {"providers": import_all()}


def register_datasource(manifest_path: str) -> dict:
    """Register a datasource manifest into the ontology database.

    Args:
        manifest_path: Path to YAML/JSON manifest file, or Python module path "pkg.mod:CATALOG"

    Returns:
        Summary of registration result with counts of registered entities/functions/concepts
    """
    from fd_open_data_protocol.loader import load_catalog
    from fd_open_data_mcp.catalog.register import register_datasource as _register

    s = _session()
    try:
        manifest = load_catalog(manifest_path)
        result = _register(manifest, s)
        # Add entity definitions count for clarity
        return {
            "name": manifest.name,
            "functions": result.get("functions", 0),
            "columns": result.get("columns", 0),
            "concepts": result.get("concepts", 0),
            "bindings": result.get("bindings", 0),
            "entities": result.get("entities", 0),
            "entity_definitions": result.get("entity_definitions", 0),
            "relationships": result.get("relationships", 0),
        }
    finally:
        s.close()


# ─── Write operations ───────────────────────────────────────────────────────
def update_entity(
    entity_type: str,
    code: str,
    name_en: str | None = None,
    name_zh: str | None = None,
    metadata: dict | None = None,
) -> dict:
    """Update or create an entity in the ontology database.

    This is an admin tool for updating entity metadata after initial registration.

    Args:
        entity_type: Entity type (country, stock, industry, etc.)
        code: Entity canonical identifier (ISO code, ticker, classification code)
        name_en: Optional English name override
        name_zh: Optional Chinese name override
        metadata: Optional metadata dict (merged with existing)

    Returns:
        {status: "created"|"updated", entity_type, code, id}
    """
    from pydantic import BaseModel, Field

    class UpdateEntityParams(BaseModel):
        entity_type: str = Field(..., description="Entity type")
        code: str = Field(..., description="Canonical ID")
        name_en: str | None = None
        name_zh: str | None = None
        metadata: dict | None = None

    params = UpdateEntityParams(entity_type=entity_type, code=code, name_en=name_en, name_zh=name_zh, metadata=metadata)

    from fd_open_data_mcp.catalog.register import upsert_entity
    from fd_open_data_mcp.models import Entity

    s = _session()
    try:
        # Create a minimal entity spec from params
        class EntitySpec:
            def __init__(self, p):
                self.entity_type = p.entity_type
                self.code = p.code
                self.name_en = p.name_en
                self.name_zh = p.name_zh
                self.metadata = p.metadata
                self.relationships = None

        entity_spec = EntitySpec(params)
        entity, status = upsert_entity(s, entity_spec, source_name="admin_update")
        s.commit()
        # Entity write: drop the cached graph + cached search results now,
        # not after the TTL (engines/search_cache singletons).
        engines.invalidate_graph()
        engines.invalidate_searches()
        return {"status": status, "entity_type": entity.entity_type, "code": entity.code, "id": entity.id}
    except Exception as e:
        s.rollback()
        raise
    finally:
        s.close()


def update_concept(
    concept_code: str,
    entity_type: str,
    name_en: str | None = None,
    name_zh: str | None = None,
    verified: bool | None = None,
) -> dict:
    """Update concept metadata (name, verification status).

    Args:
        concept_code: Concept code to update
        entity_type: Entity type filter
        name_en: Optional English name update
        name_zh: Optional Chinese name update
        verified: Optional verified flag update

    Returns:
        {affected_count: N, concept_ids: [...]}
    """
    from fd_open_data_mcp.models import Concept

    s = _session()
    try:
        q = s.query(Concept).filter_by(code=concept_code, entity_type=entity_type)
        affected_count = 0
        concept_ids = []
        for concept in q:
            if name_en is not None and concept.name_en != name_en:
                concept.name_en = name_en
            if name_zh is not None and concept.name_zh != name_zh:
                concept.name_zh = name_zh
            if verified is not None and concept.verified != verified:
                concept.verified = verified
            affected_count += 1
            concept_ids.append(concept.id)

        s.commit()
        # Concept write: cached search results are stale — drop them now.
        engines.invalidate_searches()
        return {"affected_count": affected_count, "concept_ids": concept_ids}
    except Exception as e:
        s.rollback()
        raise
    finally:
        s.close()


def update_binding(
    column_id: int,
    concept_code: str,
    entity_type: str,
    confidence: float | None = None,
    provenance: str | None = None,
    reviewed: bool | None = None,
) -> dict:
    """Update concept binding confidence/provenance/review status.

    Args:
        column_id: FunctionColumn.id to update
        concept_code: Target concept code
        entity_type: Target entity type
        confidence: Optional confidence score update
        provenance: Optional provenance update (llm/manual/admin)
        reviewed: Optional reviewed flag update

    Returns:
        {affected_count: N, binding_ids: [...]}
    """
    from fd_open_data_mcp.models import ConceptBinding, Concept

    s = _session()
    try:
        # Resolve concept to ID
        concept = s.query(Concept).filter_by(code=concept_code, entity_type=entity_type).first()
        if concept is None:
            return {"error": f"Concept not found: {concept_code}/{entity_type}", "affected_count": 0}

        q = s.query(ConceptBinding).filter_by(concept_id=concept.id, column_id=column_id)
        affected_count = 0
        binding_ids = []

        for binding in q:
            updated = False
            if confidence is not None and binding.confidence != confidence:
                binding.confidence = confidence
                updated = True
            if provenance is not None and binding.provenance != provenance:
                binding.provenance = provenance
                updated = True
            if reviewed is not None and binding.reviewed != reviewed:
                binding.reviewed = reviewed
                updated = True

            if updated:
                affected_count += 1
                binding_ids.append(binding.id)

        s.commit()
        return {"affected_count": affected_count, "binding_ids": binding_ids}
    except Exception as e:
        s.rollback()
        raise
    finally:
        s.close()


# ─── Semantic layer ─────────────────────────────────────────────────────────
def consume_concepts() -> dict:
    """Seed concept families + variables from the protocol vocabulary."""
    from fd_open_data_mcp.semantic.concepts import consume_indicator_defs

    s = _session()
    try:
        return consume_indicator_defs(s)
    finally:
        s.close()


def propose_bindings() -> dict:
    """Propose column->concept bindings (propose-and-confirm; below-threshold withheld)."""
    from fd_open_data_mcp.semantic.bindings import propose_bindings as _propose

    s = _session()
    try:
        return _propose(s)
    finally:
        s.close()


def list_concepts(
    entity_type: str | None = None, concept_family: str | None = None,
    query: str | None = None,
    limit: int = 500, offset: int = 0,
) -> list[dict]:
    """List concepts (Variables) with their concept family; optionally filtered.

    Paginated: rows are ordered by (entity_type, code, id) and a page returns at
    most ``limit`` rows (clamped to 1000). Page with increasing ``offset`` until
    a page comes back shorter than ``limit`` — that enumerates the full catalog
    even when one entity type exceeds the per-call cap.

    The catalog also serves verified entries of the unified indicator registry
    (world_bank / gta_panel / china_city_panel / fd_open_data mirror sources).
    Registry rows are appended after the native rows, ordered by
    (domain, semantic_code); they carry additive ``native_code`` and
    ``source_db`` fields, so an entry is findable by either identifier, and a
    ``read_via`` hint naming the domain tool that serves its values. Reading
    a registry-only indicator: pass its semantic_code (or native_code) as
    ``concept_id`` to ``read`` / ``read_series`` — the read routes
    transparently through the indicator's source-database read channel.
    Entries whose semantic_code duplicates a non-deprecated native concept
    code are deduped (native row wins); deprecated legacy rows never shadow a
    verified entry.

    Args:
        entity_type: restrict to one entity type (country, stock, ...)
            — registry rows carry no entity type and are excluded by this filter
        concept_family: restrict to one concept family id (GDP, Population, ...)
            — registry rows carry no family and are excluded by this filter
        query: optional case-insensitive substring matched against
            code / name_en / name_zh (and native_code on registry rows);
            default None = unfiltered
        limit: page size, 1..1000 (default 500)
        offset: rows to skip (default 0)
    """
    from fd_open_data_mcp.semantic.concepts import list_concepts_with_family

    s = _session()
    try:
        return list_concepts_with_family(
            s, entity_type=entity_type, concept_family=concept_family,
            query=query, limit=limit, offset=offset,
        )
    finally:
        s.close()


def list_concept_families(limit: int = 500, offset: int = 0) -> list[dict]:
    """List the concept families (the curated semantic vocabulary) + variable counts.

    Paginated with the same ``limit`` (1..1000) / ``offset`` semantics as
    ``list_concepts``, ordered by family code.
    """
    from fd_open_data_mcp.semantic.concepts import list_concept_families as _list

    s = _session()
    try:
        return _list(s, limit=limit, offset=offset)
    finally:
        s.close()


def list_registry_entries(
    status: str | None = None, limit: int = 500, offset: int = 0,
    scope: str | None = None,
) -> list[dict] | dict:
    """Enumerate the WHOLE unified indicator registry — verified AND not.

    The registration-surface enumeration channel (tiered browsing sync, e.g.
    the public indicator catalog): every registered entry, each carrying its
    authoritative ``verified`` flag (true = directly readable caliber,
    false = registered/on-demand caliber). This is deliberately PARALLEL to
    the catalog: ``list_concepts`` / ai_search / read keep their verified
    gate untouched — unverified entries stay out of the catalog, search and
    every read channel, and this tool does not change that.

    Paginated like ``list_concepts``: rows ordered by (source_db, native_code),
    ``limit`` clamped to 1..1000; page with increasing ``offset`` until a page
    comes back shorter than ``limit`` — that enumerates the full registry
    (57k+ entries at ~1000/page).

    Args:
        status: None = all entries (default); "verified" = only the verified
            subset; "registered" = only the not-verified subset (never-yet-
            reviewed rows count as registered). Any other value is an
            explicit ``invalid_status`` error.
        limit: page size, 1..1000 (default 500)
        offset: rows to skip (default 0)
        scope: optional named retrieval scope (see scope_list). This tool is
            cross-source, so the scope's allow-lists filter the returned rows
            (source_db above all — 「源即 scope」); the response then names the
            scope that governed it, so a scope-emptied page is distinguishable
            from true absence. An unknown scope is an explicit
            ``unknown_scope`` error, never an empty result.
    """
    from fd_open_data_mcp.semantic.registry_catalog import list_registry_entries as _list

    if status is not None and status not in ("verified", "registered"):
        return {
            "error": "invalid_status",
            "detail": (
                f"status must be omitted/None (all entries), 'verified' "
                f"or 'registered'; got {status!r}"
            ),
        }

    resolved, error = _resolve_scope_for_search(scope)
    if error is not None:
        return error

    s = _session()
    try:
        rows = _list(s, status=status, limit=limit, offset=offset,
                     scope_rules=resolved["rules"] if resolved else None)
    finally:
        s.close()

    if resolved is None:
        return rows
    # Scoped cross-source enumeration (indicator-scope D4): the scope's
    # allow-lists are pushed into the SQL (page over the in-scope set, not a
    # post-page filter). The payload still names the scope so scoped emptiness
    # is explainable, and the per-(scope, day) hit counters see the call.
    return _finish_scoped_search(
        resolved, {"entries": rows, "count": len(rows)}, result_key="entries",
    )


def record_concept_mapping(
    concept_id: int,
    vocabulary: str,
    term: str,
    relation: str,
    confidence: float = 1.0,
    provenance: str = "manual",
    reviewed: bool = False,
) -> dict:
    """Assert that a Variable maps to an external vocabulary term.

    Args:
        concept_id: Variable (concepts.id) being mapped
        vocabulary: external vocabulary, e.g. datacommons / worldbank / wikidata / xbrl-us-gaap / sdmx
        term: the external identifier or code, e.g. SP.POP.TOTL or Q148
        relation: SKOS mapping property — exact / close / broader / narrower / related
        confidence: 0..1; below the review threshold it is flagged pending review
        provenance: registry / manual / llm
        reviewed: mark the assertion as reviewed

    Returns:
        {mapping: {...}, created: bool}
    """
    from fd_open_data_mcp.semantic.crosswalk import record_mapping

    s = _session()
    try:
        row, created = record_mapping(
            s, concept_id, vocabulary, term, relation,
            confidence=confidence, provenance=provenance, reviewed=reviewed,
        )
        s.commit()
        return {"mapping": row.toDict(), "created": created}
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def list_concept_mappings(
    concept_id: int | None = None,
    vocabulary: str | None = None,
    term: str | None = None,
) -> list[dict]:
    """List concept mappings forward (by Variable) or in reverse (by external term).

    Args:
        concept_id: restrict to one Variable
        vocabulary: restrict to one external vocabulary
        term: restrict to one external term — with `vocabulary` this is the
            reverse lookup ("which Variables map to SP.POP.TOTL?")

    Returns:
        Mappings with relation, confidence, provenance, review state, the
        Variable they belong to, and a `pending_review` flag.
    """
    from fd_open_data_mcp.semantic.crosswalk import list_mappings

    s = _session()
    try:
        return list_mappings(s, concept_id=concept_id, vocabulary=vocabulary, term=term)
    finally:
        s.close()


def import_crosswalks() -> dict:
    """Ingest the shipped crosswalk registry (crosswalks/*.yaml) as mappings."""
    from fd_open_data_mcp.semantic.crosswalk import import_crosswalks as _import

    s = _session()
    try:
        return _import(s)
    finally:
        s.close()


def list_bindings(concept_code: str | None = None) -> list[dict]:
    """List column->concept bindings (optionally filtered by concept code)."""
    from fd_open_data_mcp.models import Concept, ConceptBinding

    s = _session()
    try:
        q = s.query(ConceptBinding)
        if concept_code:
            c = s.query(Concept).filter_by(code=concept_code).first()
            if c is not None:
                q = q.filter_by(concept_id=c.id)
        return [b.toDict() for b in q.limit(500).all()]
    finally:
        s.close()


def review_bindings() -> list[dict]:
    """Return the below-threshold review queue (propose-and-confirm)."""
    from fd_open_data_mcp.semantic.bindings import review_queue

    s = _session()
    try:
        return [b.toDict() for b in review_queue(s)]
    finally:
        s.close()


def confirm_binding(binding_id: int) -> dict:
    """Confirm a binding in the review queue (provenance -> manual)."""
    from fd_open_data_mcp.semantic.bindings import confirm_binding as _confirm

    s = _session()
    try:
        b = _confirm(s, binding_id)
        return b.toDict() if b is not None else {"error": "binding not found"}
    finally:
        s.close()


# ─── Entity identity ────────────────────────────────────────────────────────
def seed_entity_identifiers() -> dict:
    """Seed akshare/yfinance (stocks) and worldbank (countries) identifier mappings."""
    from fd_open_data_mcp.entities.resolver import (
        seed_country_identifiers, seed_stock_identifiers,
    )

    s = _session()
    try:
        return {"stocks": seed_stock_identifiers(s), "countries": seed_country_identifiers(s)}
    finally:
        s.close()


def resolve_entity(
    entity_type: str | None = None,
    entity_id: int | None = None,
    source: str | None = None,
    identifier: str | None = None,
) -> dict:
    """Resolve an entity <-> per-source identifier, in either direction.

    Forward (entity -> identifier), the default:
        resolve_entity(entity_type="country", entity_id=1, source="worldbank")
        -> {"identifier": "CN"}   (or null when that source has no mapping)

    Reverse (external anchor -> entity), pass `identifier` instead of the
    entity: `wikidata` (QID, e.g. Q148) and `datacommons` (DCID, e.g.
    country/CHN) are the anchor sources.
        resolve_entity(source="wikidata", identifier="Q148")
        -> {"match": {"entity_type": "country", "code": "CN", ...}}
        An identifier no entity carries returns {"match": null}, not an error.
    """
    from fd_open_data_mcp.entities.resolver import (
        find_entity_by_identifier, resolve_identifier,
    )

    s = _session()
    try:
        if identifier is not None:
            if not source:
                return {"match": None, "error": "source is required with identifier"}
            match = find_entity_by_identifier(s, source, identifier)
            if match is None:
                return {"match": None, "note": "no entity carries this identifier"}
            return {"match": match}

        if not (entity_type and source) or entity_id is None:
            return {"identifier": None,
                    "error": "pass (entity_type, entity_id, source) or (source, identifier)"}
        ident = resolve_identifier(s, entity_type, entity_id, source)
        return {"identifier": ident} if ident else {
            "identifier": None, "note": "no mapping; source will be skipped"}
    finally:
        s.close()


def add_entity_identifier(entity_type: str, entity_id: int, source: str, identifier: str) -> dict:
    """Upsert a per-source entity identifier."""
    from fd_open_data_mcp.entities.resolver import add_identifier

    s = _session()
    try:
        return add_identifier(s, entity_type, entity_id, source, identifier).toDict()
    finally:
        s.close()


# ─── Entity graph ────────────────────────────────────────────────────────────
#: 单次 `list_entities` 的行数上限（harden-fleet-tool-face-and-queue 3.2）。
#: 与 `hotel_series` 的 60 点是同一条压缩风暴链的两半：一次
#: `list_entities(limit=100)` 实测把 100 条 × 六字段（含 metadata JSONB）塞进
#: 单条 tool/result，叠加技能清单后小窗口模型三四步就进 `context pressure`。
#: 默认给 50 行且**不带** metadata（要挑实体不需要它），翻页用 offset/limit，
#: 需要全字段时显式 `include_metadata=True`。
LIST_ENTITIES_MAX_ROWS = 50

#: Hard cap for the search tools' `limit` — the same context-blowup guard as
#: `LIST_ENTITIES_MAX_ROWS`, but the vector/registry merge returns fat rows.
MAX_SEARCH_RESULTS = 200


def _clamp_tool_limit(limit, default: int, maximum: int) -> int:
    """Clamp a caller-supplied page size into [1, maximum] (0/negative -> 1)."""
    try:
        n = int(limit)
    except (TypeError, ValueError):
        return default
    return max(1, min(n, maximum))


def list_entities(entity_type: str, limit: int = LIST_ENTITIES_MAX_ROWS,
                  offset: int = 0, include_metadata: bool = False) -> dict:
    """List entities of one type (read-only, payload-capped by default).

    Args:
        entity_type: country / city / company / stock / etf / bond / index / future / crypto
        limit: rows to return; defaults to a small page, raise it only when you
            really need many rows at once
        offset: rows to skip — combine with `limit` to page through the whole type
        include_metadata: include each row's metadata JSON. Omitted by default:
            it is the bulk of the payload and is rarely needed to pick an entity.
    """
    from fd_open_data_mcp.entity_graph_tools import count_entities
    from fd_open_data_mcp.entity_graph_tools import list_entities as _list

    # 默认 50，但**显式提高必须生效**，不能静默截断：调用方要全字段时会显式
    # limit=ROWS，原实现把上限与默认值钉成同一个数（50），显式提高被吞——这正是
    # test_entity_anchors 钉住的行为契约。真硬顶给 1000（与 list_concepts 等一致）。
    cap = _clamp_tool_limit(limit, LIST_ENTITIES_MAX_ROWS, 1000)
    rows = _list(entity_type, cap, offset)
    if not include_metadata:
        rows = [{k: v for k, v in row.items() if k != "metadata"} for row in rows]
    total = count_entities(entity_type)
    out: dict = {"entity_type": entity_type, "count": len(rows),
                 "total_count": total, "offset": offset, "rows": rows}
    if offset + len(rows) < total:
        out["truncated"] = {
            "returned": len(rows),
            "total": total,
            "how_to_get_more": f"用 offset={offset + len(rows)} 取下一页，"
                               "或显式提高 limit",
        }
        out["notes"] = [
            f"已按体积上限只返回 {len(rows)} 行（共 {total} 行）；"
            "翻页用 offset/limit，metadata 字段需显式传 include_metadata=True",
        ]
    return out


def get_entity(entity_type: str, code: str) -> dict | None:
    """Look up one entity by exact type+code (ticker AAPL, country CN).
    Use when the code is known; do not use search tools for this."""
    from fd_open_data_mcp.entity_graph_tools import get_entity as _get

    return _get(entity_type, code)


def add_entity(
    entity_type: str,
    code: str,
    name_en: str | None = None,
    name_zh: str | None = None,
    metadata: dict | None = None,
) -> dict:
    """Add a new entity to the registry."""
    from fd_open_data_mcp.entity_graph_tools import add_entity as _add

    result = _add(entity_type, code, name_en, name_zh, metadata)
    engines.invalidate_graph()
    engines.invalidate_searches()
    return result


def list_relationships(entity_type: str, code: str, direction: str = "outgoing") -> list[dict]:
    """List relationships for an entity."""
    from fd_open_data_mcp.entity_graph_tools import list_relationships as _list

    return _list(entity_type, code, direction)


def add_relationship(
    source_entity_type: str,
    source_code: str,
    relation_type: str,
    target_entity_type: str,
    target_code: str,
    valid_from: str | None = None,
    valid_to: str | None = None,
    metadata: dict | None = None,
) -> dict:
    """Add a new relationship between two entities."""
    from fd_open_data_mcp.entity_graph_tools import add_relationship as _add

    result = _add(source_entity_type, source_code, relation_type, target_entity_type, target_code, valid_from, valid_to, metadata)
    engines.invalidate_graph()
    engines.invalidate_searches()
    return result


# ─── Graph search (NetworkX) ─────────────────────────────────────────────────
def graph_search(
    algorithm: str,
    start_entity_code: str,
    end_entity_code: str | None = None,
    max_depth: int = 3,
    entity_type_filter: str | None = None,
) -> dict:
    """Perform graph-based entity relationship queries using NetworkX.

    Args:
        algorithm: Graph algorithm to use. Options:
            - "bfs": Breadth-first search traversal
            - "dfs": Depth-first search traversal
            - "neighbors": Get direct neighbors
            - "shortest_path": Find shortest path between two entities
            - "subgraph": Extract subgraph by entity type
            - "ego_graph": Extract ego graph centered on entity
            - "statistics": Get graph statistics
        start_entity_code: Starting entity code (e.g., "AAPL", "CN")
        end_entity_code: Ending entity code (required for shortest_path)
        max_depth: Maximum traversal depth (default: 3)
        entity_type_filter: Filter results by entity type (e.g., "country", "stock")

    Returns:
        Dictionary with query results depending on algorithm:
        - bfs/dfs: List of entities with depth info
        - neighbors: List of neighbor entities with relationship info
        - shortest_path: List of entities in the path
        - subgraph/ego_graph: Dict with nodes and edges
        - statistics: Graph statistics (node count, edge count, etc.)

    Examples:
        # BFS traversal from Apple
        graph_search("bfs", "AAPL", max_depth=2)

        # Shortest path from Apple to China
        graph_search("shortest_path", "AAPL", "CN")

        # Get all neighbors of Apple
        graph_search("neighbors", "AAPL")

        # Get graph statistics
        graph_search("statistics", "")
    """
    # Shared singleton: the graph (and its TTL cache) survives across calls
    # (engines.get_graph_manager; entity writes invalidate it explicitly).
    from fd_open_data_mcp import engines as _engines

    def _run() -> dict:
        graph_manager = _engines.get_graph_manager()
        try:
            # Validate algorithm
            valid_algorithms = ["bfs", "dfs", "neighbors", "shortest_path", "subgraph", "ego_graph", "statistics"]
            if algorithm not in valid_algorithms:
                return {
                    "error": f"Invalid algorithm: {algorithm}. Valid options: {valid_algorithms}"
                }

            # Handle statistics (doesn't need start_entity_code)
            if algorithm == "statistics":
                return graph_manager.get_statistics()

            # Validate start_entity_code
            if not start_entity_code:
                return {"error": "start_entity_code is required for this algorithm"}

            # Find start node
            start_node = graph_manager.find_node_by_code(start_entity_code, entity_type_filter)
            if start_node is None:
                return {"error": f"Entity not found: {start_entity_code}"}

            # Execute algorithm
            if algorithm == "bfs":
                results = graph_manager.bfs_traversal(start_node, max_depth, entity_type_filter)
                return {
                    "algorithm": "bfs",
                    "start_entity": start_entity_code,
                    "max_depth": max_depth,
                    "results": results,
                    "count": len(results)
                }

            elif algorithm == "dfs":
                results = graph_manager.dfs_traversal(start_node, max_depth, entity_type_filter)
                return {
                    "algorithm": "dfs",
                    "start_entity": start_entity_code,
                    "max_depth": max_depth,
                    "results": results,
                    "count": len(results)
                }

            elif algorithm == "neighbors":
                results = graph_manager.get_neighbors(start_node, entity_type_filter)
                return {
                    "algorithm": "neighbors",
                    "entity": start_entity_code,
                    "results": results,
                    "count": len(results)
                }

            elif algorithm == "shortest_path":
                if not end_entity_code:
                    return {"error": "end_entity_code is required for shortest_path algorithm"}

                end_node = graph_manager.find_node_by_code(end_entity_code, entity_type_filter)
                if end_node is None:
                    return {"error": f"Entity not found: {end_entity_code}"}

                results = graph_manager.shortest_path(start_node, end_node)
                if not results:
                    return {
                        "algorithm": "shortest_path",
                        "start_entity": start_entity_code,
                        "end_entity": end_entity_code,
                        "results": [],
                        "message": "No path found between entities"
                    }

                return {
                    "algorithm": "shortest_path",
                    "start_entity": start_entity_code,
                    "end_entity": end_entity_code,
                    "results": results,
                    "path_length": len(results) - 1
                }

            elif algorithm == "subgraph":
                if not entity_type_filter:
                    return {"error": "entity_type_filter is required for subgraph algorithm"}

                results = graph_manager.get_subgraph_by_type(entity_type_filter, max_nodes=100)
                return {
                    "algorithm": "subgraph",
                    "entity_type": entity_type_filter,
                    "nodes": results["nodes"],
                    "edges": results["edges"],
                    "node_count": len(results["nodes"]),
                    "edge_count": len(results["edges"])
                }

            elif algorithm == "ego_graph":
                results = graph_manager.get_ego_graph(start_node, radius=max_depth)
                return {
                    "algorithm": "ego_graph",
                    "center_entity": start_entity_code,
                    "radius": max_depth,
                    "nodes": results["nodes"],
                    "edges": results["edges"],
                    "node_count": len(results["nodes"]),
                    "edge_count": len(results["edges"])
                }

        except Exception as e:
            return {"error": f"Graph search failed: {str(e)}"}
    return cached_search(
        "graph_search",
        {"algorithm": algorithm, "start_entity_code": start_entity_code,
         "end_entity_code": end_entity_code, "max_depth": max_depth,
         "entity_type_filter": entity_type_filter},
        _run,
    )


# ─── Semantic search ────────────────────────────────────────────────────────
def _resolve_scope_for_search(scope: str | None) -> tuple[dict | None, dict | None]:
    """Resolve the effective scope for a search tool.

    Returns ``(resolved, error)``: ``error`` is the explicit unknown-scope
    payload when the caller named a scope that does not exist (never an empty
    result set — spec「Unknown scope errors clearly」). Resolution happens
    BEFORE the result cache so the cache key carries the effective scope and
    differently-scoped callers never share an entry.
    """
    from fd_open_data_mcp import scoping

    s = _session()
    try:
        try:
            return scoping.resolve_scope(s, scope), None
        except scoping.ScopeNotFound as exc:
            return None, {
                "error": "unknown_scope", "scope": exc.name,
                "detail": str(exc),
                "hint": "list known scopes with scope_list",
            }
    finally:
        s.close()


def _scope_cache_key(resolved: dict | None) -> str | None:
    return resolved["name"] if resolved else None


def _finish_scoped_search(resolved: dict | None, out: dict,
                          result_key: str = "results") -> dict:
    """Filter a search payload by the scope in effect + disclose it + count it.

    Filtering happens after the merge with registry hits so both corpora are
    constrained; the response always names the scope when one is in effect —
    including (especially) when filtering leaves zero results (spec「Scoped
    emptiness is explainable」). Unscoped calls return the payload untouched.
    """
    if resolved is None:
        return out
    from fd_open_data_mcp import scoping

    filtered = scoping.filter_result_rows(out.get(result_key) or [], resolved["rules"])
    out[result_key] = filtered
    out["count"] = len(filtered)
    out["scope"] = scoping.scope_metadata(resolved)
    s = _session()
    try:
        scoping.record_hit(s, resolved["name"], len(filtered))
    finally:
        s.close()
    return out


#: Ceiling for the scoped-search backfill loop below (rows fetched per page).
MAX_SCOPED_SEARCH_FETCH = 2000


def _scoped_backfill(fetch, resolved: dict | None,
                     limit: int) -> tuple[list[dict], bool]:
    """Return ``(rows, capped)`` for up to ``limit`` in-scope rows.

    Scope filtering is in memory (the vector backend has no scope predicate),
    so a fixed top-K can be entirely outside the scope and a scoped client
    would otherwise see an empty first page and stop. Fetch with a growing
    window until ``limit`` in-scope rows are found or the corpus is exhausted.
    ``capped`` is True when the window hit ``MAX_SCOPED_SEARCH_FETCH`` before
    finding ``limit`` in-scope rows — the caller must surface that, not return
    a silent empty page. Shortcut: exhaustion is inferred from a short fetch
    (the merge caps at ``n``); upgrade to SQL pushdown if the backend gains one.
    """
    if resolved is None:
        return fetch(max(1, limit)), False
    from fd_open_data_mcp import scoping

    n = max(1, limit)
    while True:
        rows = fetch(n)
        kept = scoping.filter_result_rows(rows, resolved["rules"])
        if len(kept) >= limit:
            return kept[:limit], False
        if len(rows) < n:
            return kept[:limit], False
        if n >= MAX_SCOPED_SEARCH_FETCH:
            return kept[:limit], True
        n = min(n * 2, MAX_SCOPED_SEARCH_FETCH)

def semantic_search(
    query: str,
    entity_type: str | None = None,
    frequency: str | None = None,
    limit: int = 20,
    scope: str | None = None,
) -> dict:
    """Search concepts semantically using vector embeddings.

    Returns {cached, count, results}: results are the matching concepts with
    scores, ordered by similarity; cached=true marks a TTL-cache hit. Pass
    ``scope`` to constrain retrieval to a named scope (see scope_list); a
    scoped response names the scope that governed it.
    """
    from fd_open_data_mcp.semantic_search import semantic_search as _search
    from fd_open_data_mcp.semantic.registry_search import (
        merge_registry_hits,
        search_registry,
        take_degraded_reason,
    )

    resolved, error = _resolve_scope_for_search(scope)
    if error is not None:
        return error
    limit = _clamp_tool_limit(limit, 20, MAX_SEARCH_RESULTS)

    def run():
        def _rank(c):
            sim = c.get("similarity", 0.0)
            return (round(sim / 0.05), 1 if c.get("has_binding") else 0, sim)

        def fetch(n):
            results = _search(query, entity_type, frequency, n)
            # Registry corpus (spec semantic-search「语料覆盖」): verified
            # registry-only indicators join the ranking; local concepts win
            # semantic_code collisions. Same binding-aware key as the concept
            # search — registry entries carry no bindings.
            registry_hits = search_registry(query, n)
            return merge_registry_hits(results, registry_hits, limit=n, key=_rank)

        rows, capped = _scoped_backfill(fetch, resolved, limit)
        degraded = take_degraded_reason()
        out = {"count": len(rows), "results": rows}
        if capped:
            out["scope_backfill_capped"] = True
            out["truncated"] = True
        if degraded:
            # 本地结果仍然有效，故不整单失败；但"registry 没贡献"与"registry
            # 取不到"必须可区分——前者是完整答案，后者是部分答案。
            out["degraded"] = True
            out["degraded_reason"] = degraded
        return out

    out = cached_search(
        "semantic_search",
        {"query": query, "entity_type": entity_type, "frequency": frequency,
         "limit": limit, "scope": _scope_cache_key(resolved)},
        run,
    )
    return _finish_scoped_search(resolved, out)


def semantic_search_entities(
    query: str,
    entity_type: str | None = None,
    limit: int = 20,
) -> dict:
    """Search entities semantically using vector embeddings.

    Args:
        query: Natural language query (e.g., "Asian countries", "technology companies")
        entity_type: Optional filter by entity type (country, stock, industry, etc.)
        limit: Maximum number of results to return

    Returns:
        {cached, count, results}: entities with similarity scores, sorted by
        relevance; cached=true marks a TTL-cache hit.
    """
    search = engines.get_entity_search()
    limit = _clamp_tool_limit(limit, 20, MAX_SEARCH_RESULTS)

    def run():
        results = search.search(query, entity_type, limit)
        return {"count": len(results), "results": results}

    return cached_search(
        "semantic_search_entities",
        {"query": query, "entity_type": entity_type, "limit": limit},
        run,
    )


def semantic_search_unified(
    query: str,
    entity_type: str | None = None,
    limit: int = 20,
    scope: str | None = None,
) -> dict:
    """Unified semantic search across both entities and concepts.

    Args:
        query: Natural language query
        entity_type: Optional filter by entity type (applies to entities only)
        limit: Maximum number of results to return
        scope: Optional named retrieval scope constraining concept results

    Returns:
        {cached, count, results}: entities and concepts with similarity
        scores, merged and sorted; cached=true marks a TTL-cache hit.
    """
    search = engines.get_entity_search()
    from fd_open_data_mcp.semantic.registry_search import (
        merge_registry_hits,
        search_registry,
        take_degraded_reason,
    )

    resolved, error = _resolve_scope_for_search(scope)
    if error is not None:
        return error
    limit = _clamp_tool_limit(limit, 20, MAX_SEARCH_RESULTS)

    def run():
        def fetch(n):
            results = search.search_unified(query, entity_type, n)
            # Registry entries merge on the same similarity-descending order
            # (spec「语料覆盖」); dedupe keeps the local concept on code collisions.
            registry_hits = search_registry(query, n)
            return merge_registry_hits(
                results, registry_hits, limit=n,
                key=lambda r: r.get("similarity", 0.0),
            )

        rows, capped = _scoped_backfill(fetch, resolved, limit)
        out = {"count": len(rows), "results": rows}
        if capped:
            out["scope_backfill_capped"] = True
            out["truncated"] = True
        return out

    out = cached_search(
        "semantic_search_unified",
        {"query": query, "entity_type": entity_type, "limit": limit,
         "scope": _scope_cache_key(resolved)},
        run,
    )
    return _finish_scoped_search(resolved, out)


def re_embed_concept(concept_id: int) -> dict:
    """Re-embed a single concept."""
    from fd_open_data_mcp.semantic_search import re_embed_concept as _re_embed

    result = _re_embed(concept_id)
    # Stored embeddings changed: cached search results are stale.
    engines.invalidate_searches()
    return result


# ─── AI search (orchestrates all layers) ────────────────────────────────────
def ai_search(
    query: str,
    entity_type: str | None = None,
    limit: int = 20,
    include_values: bool = False,
    value_date: str | None = None,
    scope: str | None = None,
) -> dict:
    """Default search entry point — call this for fuzzy/natural-language discovery.
    Superset of semantic_search/semantic_search_entities/semantic_search_unified
    (concepts + entities + cached values); do not call those in parallel with this.

    Args:
        query: Natural language query (e.g., "Asian inflation indicators")
        entity_type: Filter by entity type (country, stock, industry, etc.)
        limit: Maximum number of concepts to return
        include_values: If True, fetch actual values from semantic_observations
        value_date: Date for values (e.g., "2024-01-01") - only if include_values=True
        scope: Optional named retrieval scope constraining the concepts list;
            the response names the scope that governed it (see scope_list)

    Returns:
        Dictionary with concepts, entities, and optionally values; carries a
        cached=true marker when served from the TTL result cache.
    """
    from fd_open_data_mcp.ai_search import ai_search as _ai_search
    from fd_open_data_mcp.semantic.registry_search import (
        merge_registry_hits,
        search_registry,
        take_degraded_reason,
    )

    resolved, error = _resolve_scope_for_search(scope)
    if error is not None:
        return error
    limit = _clamp_tool_limit(limit, 20, MAX_SEARCH_RESULTS)

    def _run():
        holder: dict = {}

        def fetch(n):
            result = _ai_search(query, entity_type, n, include_values, value_date)
            holder["result"] = result
            # Registry-only indicators ride the concepts list tail so they stay
            # discoverable even when zero local concepts match (spec「语料覆盖」);
            # each carries result_type="registry", deduped against concept codes.
            registry_hits = search_registry(query, n)
            result["concepts"] = merge_registry_hits(
                result.get("concepts", []), registry_hits, limit=n,
            )
            return result["concepts"]

        concepts, capped = _scoped_backfill(fetch, resolved, limit)
        result = holder["result"]
        result["concepts"] = concepts
        if capped:
            result["scope_backfill_capped"] = True
            result["truncated"] = True
        return result

    out = cached_search(
        "ai_search",
        {
            "query": query,
            "entity_type": entity_type,
            "limit": limit,
            "include_values": include_values,
            "value_date": value_date,
            "scope": _scope_cache_key(resolved),
        },
        _run,
    )
    return _finish_scoped_search(resolved, out, result_key="concepts")


# ─── Source ranking ─────────────────────────────────────────────────────────
def rank_sources(concept_id: int, requested_date: str | None = None) -> list[dict]:
    """Rank candidate sources for a concept (best-first) with composite scores."""
    from fd_open_data_mcp.ranking.scorer import rank_sources_for_concept

    s = _session()
    try:
        return rank_sources_for_concept(s, concept_id, requested_date)
    finally:
        s.close()


# ─── Retrieval scopes (indicator-scope) ─────────────────────────────────────
def _scope_error(exc: Exception) -> dict:
    """CRUD/validation failures as explicit payloads, not raises."""
    from fd_open_data_mcp import scoping

    if isinstance(exc, scoping.ScopeNotFound):
        return {"error": "unknown_scope", "scope": exc.name, "detail": str(exc)}
    return {"error": "invalid_scope", "detail": str(exc)}


def scope_create(name: str, rules: dict, description: str | None = None) -> dict:
    """Create a named retrieval scope.

    rules: allow-lists over the registry dimensions —
    ``{source_dbs: [...], domains: [...], semantic_codes: [...],
    native_codes: [...]}`` (every list optional; a scope with no allow-lists
    is rejected). Allow-list values are validated against the live
    registry_entries/concepts tables: a scope matching nothing known is
    rejected; the number of matched indicators is returned. ``unscoped`` is
    reserved. Scope is a precision/cost tool, not a permission wall.
    """
    from fd_open_data_mcp import scoping

    s = _session()
    try:
        return scoping.scope_create(s, name, rules, description)
    except Exception as exc:  # noqa: BLE001 — surfaced as explicit payloads
        s.rollback()
        return _scope_error(exc)
    finally:
        s.close()


def scope_list() -> list[dict]:
    """List every retrieval scope with its allow-list rules."""
    from fd_open_data_mcp import scoping

    s = _session()
    try:
        return scoping.scope_list(s)
    finally:
        s.close()


def scope_update(name: str, rules: dict | None = None,
                 description: str | None = None) -> dict:
    """Update a scope's rules and/or description (same validation as create)."""
    from fd_open_data_mcp import scoping

    s = _session()
    try:
        return scoping.scope_update(s, name, rules, description)
    except Exception as exc:  # noqa: BLE001
        s.rollback()
        return _scope_error(exc)
    finally:
        s.close()


def scope_delete(name: str) -> dict:
    """Delete a scope (its caller default bindings go with it; stats remain)."""
    from fd_open_data_mcp import scoping

    s = _session()
    try:
        return scoping.scope_delete(s, name)
    except Exception as exc:  # noqa: BLE001
        s.rollback()
        return _scope_error(exc)
    finally:
        s.close()


def scope_bind_caller(caller_key: str, scope_name: str) -> dict:
    """Bind a caller's default scope (applies when the caller passes no
    explicit scope; an explicit parameter — or the reserved ``unscoped`` —
    always wins). ``caller_key`` is opaque: the ``X-FD-Caller`` request
    header value for HTTP callers, or the FD_MCP_CALLER_KEY env identity for
    integrations.
    """
    from fd_open_data_mcp import scoping

    s = _session()
    try:
        return scoping.bind_caller(s, caller_key, scope_name)
    except Exception as exc:  # noqa: BLE001
        s.rollback()
        return _scope_error(exc)
    finally:
        s.close()


def scope_unbind_caller(caller_key: str) -> dict:
    """Drop a caller's default scope binding."""
    from fd_open_data_mcp import scoping

    s = _session()
    try:
        return scoping.unbind_caller(s, caller_key)
    except Exception as exc:  # noqa: BLE001
        s.rollback()
        return _scope_error(exc)
    finally:
        s.close()


def scope_list_bindings(caller_key: str | None = None) -> list[dict]:
    """List caller default-scope bindings (optionally one caller's)."""
    from fd_open_data_mcp import scoping

    s = _session()
    try:
        return scoping.list_bindings(s, caller_key)
    finally:
        s.close()


def scope_stats(scope_name: str, days: int = 30) -> dict:
    """Per-day hit counters for one scope (calls, results_returned), most
    recent first — the cost-savings evidence (spec「Scope effectiveness is
    observable」). An unknown scope is an explicit error naming it."""
    from fd_open_data_mcp import scoping

    s = _session()
    try:
        return scoping.scope_stats(s, scope_name, days)
    except Exception as exc:  # noqa: BLE001
        s.rollback()
        return _scope_error(exc)
    finally:
        s.close()


def _local_concept_for_key(session, key):
    """Return the non-deprecated Concept whose ``code`` matches ``key``.

    Used only when a registry entry's source_db has no federated read channel,
    so the entry can still be served from the local dictionary instead of
    failing with ``no_read_channel`` (spec wire-indicator-catalog: verified
    entries are advertised as 可直读). Returns None when nothing matches.
    """
    from fd_open_data_mcp.models import Concept

    key_str = str(key).strip()
    if not key_str:
        return None
    return (
        session.query(Concept)
        .filter(Concept.code == key_str, Concept.deprecated.is_(False))
        .order_by(Concept.id)
        .first()
    )


def _real_entity_type(session, entity_id: int) -> str | None:
    """The entity's own class. Reads compare against this, never against a
    row's declared type: 351,740 rows declare a class their entity is not
    (2026-11-08), so a declaration can be wrong while the entity id cannot."""
    from sqlalchemy import text

    row = session.execute(
        text("SELECT entity_type FROM entities WHERE id = :i"), {"i": entity_id}
    ).first()
    return row[0] if row else None


# ─── Concept-fetch ──────────────────────────────────────────────────────────
def read(concept_id: int | str, entity_type: str | None = None,
         entity_id: int | None = None, dates: list[str] | None = None,
         source: str | None = None, all_sources: bool = False,
         entity: str | None = None, scope: str | None = None) -> dict:
    """Read a concept for an entity over dates (read-through cache + ranked dispatch).

    Returns the unified read envelope: ``points`` (the per-date rows), plus
    ``provider`` (the serving source, or ``"mixed"`` + ``providers``),
    ``warnings`` (structured degradation events) and ``metadata``.

    Local concepts: concept_id is the numeric id; entity_type/entity_id/dates
    are required; ``source`` pins the read (and any dispatch) to one source;
    ``all_sources`` returns every held row per date, best-ranked first, without
    dispatching — for cross-source comparison.

    Registry-only indicators (catalog rows with id=None): pass the
    semantic_code (or native_code) as ``concept_id`` — the read is routed
    transparently through the indicator's source-database read channel and
    returns the same row shape; ``entity`` carries the region/country/city
    name when the channel needs one (world_bank requires it). Provenance
    travels in ``source_used``.

    ``scope`` (optional): restrict this call to a named retrieval scope — an
    indicator outside the scope returns an explicit out-of-scope response;
    the reserved name ``unscoped`` forces the full corpus.
    """
    from fd_open_data_mcp import federation, scoping
    from fd_open_data_mcp.fetch.dispatch import read as _read
    from fd_open_data_mcp.models import Concept

    if dates is None:
        raise ValueError("dates is required (list of 'YYYY-MM-DD' or 'YYYY')")

    s = _session()
    try:
        try:
            resolved = scoping.resolve_scope(s, scope)
        except scoping.ScopeNotFound as exc:
            return _read_envelope(s, None, [
                {"error": "unknown_scope", "scope": exc.name, "detail": str(exc)}])

        cid = concept_id if isinstance(concept_id, int) else None
        if cid is None and isinstance(concept_id, str) and concept_id.strip().isdigit():
            cid = int(concept_id.strip())
        # Public face narrows the DATA range too, not just the tool list
        # (openspec: public-read-surface). No-op on every other face.
        from fd_open_data_mcp.public_face import assert_concept_visible

        assert_concept_visible(s, cid if cid is not None else concept_id)
        concept = s.get(Concept, cid) if cid is not None else None

        if concept is not None:
            # Local concept — the federation path is never consulted, so a
            # business-mcp outage cannot touch this branch (spec「Local reads
            # unaffected by federation outage」).
            violation = scoping.check_read_scope(
                resolved, code=concept.code, category=concept.category,
            ) if resolved else None
            if violation:
                return _read_envelope(s, cid, [violation], source=source)
            rows = _read(s, cid, entity_type, entity_id, dates,
                         source=source, all_sources=all_sources)
            if resolved:
                scoping.record_hit(s, resolved["name"],
                                   sum(1 for r in rows if not r.get("error")))
            return _read_envelope(s, cid, rows, source=source)

        entry = federation.resolve_registry_entry(s, concept_id)
        if entry is not None:
            # A registry entry whose source_db owns a federated channel keeps
            # routing to it exactly as before. Only a channel-less source_db
            # may fall back to a local concept of the same code: those entries
            # are advertised as 可直读 yet have no way to serve values, which
            # the mirror-adapter source (fd_open_data) hits for every concept
            # it registers (change industry-vertical-supply).
            local = None
            if entry.get("source_db") not in federation.SOURCE_DB_CHANNELS:
                local = _local_concept_for_key(s, concept_id)
            if local is not None:
                rows = _read(s, local.id, entity_type, entity_id, dates,
                             source=source, all_sources=all_sources)
                if resolved:
                    scoping.record_hit(s, resolved["name"],
                                       sum(1 for r in rows if not r.get("error")))
                return _read_envelope(s, local.id, rows, source=source)
            # Registry-only indicator — route by source_db (design D1).
            violation = scoping.check_read_scope(
                resolved, code=entry.get("semantic_code"),
                category=entry.get("domain"), source_db=entry.get("source_db"),
                native_code=entry.get("native_code"),
            ) if resolved else None
            if violation:
                return _read_envelope(s, None, [violation], source=source)
            rows = federation.federated_read(s, concept_id, dates, entity=entity)
            if resolved:
                scoping.record_hit(s, resolved["name"],
                                   sum(1 for r in rows if not r.get("error")))
            return _read_envelope(s, None, rows, source=source)

        # Neither local nor registry: keep the local path's exact error
        # behavior (check_applicability raises "concept X not found").
        return _read_envelope(s, cid, _read(
            s, concept_id, entity_type, entity_id, dates,
            source=source, all_sources=all_sources), source=source)
    finally:
        s.close()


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


def read_series(concept_id: int | str, entity_type: str | None = None,
                entity_id: int | None = None, start: str = "", end: str = "",
                entity: str | None = None, scope: str | None = None,
                fill_gaps: bool = False, as_of_vintage: str | None = None) -> dict:
    """Read a series for one concept x entity over [start, end].

    Local concepts (numeric ``concept_id``): serves the stored cache only,
    highest-ranked source per point, ordered by date. It NEVER dispatches
    upstream — an empty window is a coverage fact reported as such, not a
    failure. Use ``read`` for a point read (cache + live dispatch) or
    ``fetch`` to force a refresh of one point.

    Registry-only indicators (semantic_code / native_code as ``concept_id``):
    the window is routed transparently through the indicator's source
    database read channel (same response shape; ``entity`` carries the
    region/country/city when the channel needs one). Provenance travels in
    each point's ``source_used``.

    ``scope`` (optional): restrict this call to a named retrieval scope —
    out-of-scope indicators return an explicit out-of-scope response; the
    reserved name ``unscoped`` forces the full corpus.

    Args:
        concept_id: concept (local numeric id, or registry semantic_code)
        entity_type: entity type (country, stock, fund, ...) — local reads
        entity_id: entity id — local reads
        start: window start, inclusive ('YYYY-MM-DD'; a bare 'YYYY' works)
        end: window end, inclusive
        entity: region / country / city name for registry-only reads
        scope: optional named retrieval scope
        fill_gaps: fetch the missing intervals of this window (price concepts
            only, additive — never overwrites a stored value)
        as_of_vintage: read the series **as known at** this instant (ISO date or
            datetime). Replays ``observation_revisions`` only — never fetches and
            never fills gaps. Points whose history cannot be reconstructed
            (batch-rewritten spans, spans predating revision tracking, points not
            yet written at that instant) are omitted from ``points`` and reported
            in ``vintage`` / ``vintage_details`` instead of being served as
            today's value.
    """
    from fd_open_data_mcp import federation, scoping
    from fd_open_data_mcp.entities.resolver import check_applicability
    from fd_open_data_mcp.fetch.cache import read_cache_range
    from fd_open_data_mcp.fetch.dispatch import _coerce_value
    from fd_open_data_mcp.models import Concept

    if not start or not end:
        raise ValueError("start and end are required (e.g. '2020-01-01')")
    if start > end:
        raise ValueError(f"start ({start}) is after end ({end})")

    s = _session()
    try:
        try:
            resolved = scoping.resolve_scope(s, scope)
        except scoping.ScopeNotFound as exc:
            return {"error": "unknown_scope", "scope": exc.name, "detail": str(exc)}

        cid = concept_id if isinstance(concept_id, int) else None
        if cid is None and isinstance(concept_id, str) and concept_id.strip().isdigit():
            cid = int(concept_id.strip())
        # Public face narrows the DATA range too, not just the tool list
        # (openspec: public-read-surface). No-op on every other face.
        from fd_open_data_mcp.public_face import assert_concept_visible

        assert_concept_visible(s, cid if cid is not None else concept_id)
        concept = s.get(Concept, cid) if cid is not None else None

        if concept is None:
            entry = federation.resolve_registry_entry(s, concept_id)
            if entry is not None:
                # Same fallback as `read`: only a source_db with no federated
                # channel may be served from the local concept dictionary.
                # Sources that DO own a channel are untouched.
                if entry.get("source_db") not in federation.SOURCE_DB_CHANNELS:
                    local = _local_concept_for_key(s, concept_id)
                    if local is not None:
                        concept = local
                        cid = local.id
                if concept is None:
                    violation = scoping.check_read_scope(
                        resolved, code=entry.get("semantic_code"),
                        category=entry.get("domain"),
                        source_db=entry.get("source_db"),
                        native_code=entry.get("native_code"),
                    ) if resolved else None
                    if violation:
                        return violation
                    out = federation.federated_read_series(
                        s, concept_id, start, end, entity=entity,
                    )
                    if resolved:
                        scoping.record_hit(s, resolved["name"], out.get("count", 0))
                    if not out.get("error"):
                        out.update(_envelope(s, None, out.get("points") or []))
                    return out
            if concept is None:
                cid = concept_id  # neither local nor registry: local error behavior

        check_applicability(s, cid, entity_type)
        violation = scoping.check_read_scope(
            resolved, code=concept.code, category=concept.category,
        ) if (resolved and concept is not None) else None
        if violation:
            return violation
        # Stored dates that cannot be placed on the calendar (the LATEST
        # first-crawl sentinel, garbage) are collected, not dropped: they are
        # reported in `gaps` instead of silently vanishing from the window.
        excluded: list[tuple[str, str]] = []
        rows = read_cache_range(s, cid, entity_type, entity_id, start, end,
                                excluded=excluded)
        if as_of_vintage is not None:
            # 历史时点读：只用已落库的修订重放，不取数、不填补。
            # 不可精确回放的点不返回数值——宁缺，也不拿当前值冒充当年值。
            from fd_open_data_mcp.fetch.vintage import read_range_as_of

            asof = read_range_as_of(
                s, cid, entity_type, entity_id, start, end, as_of_vintage,
            )
            out: dict = {
                "concept_id": cid, "entity_type": entity_type, "entity_id": entity_id,
                "start": start, "end": end,
                "count": asof["count"], "points": asof["values"],
                "as_of_vintage": asof["as_of_vintage"],
                "vintage": asof["vintage"],
            }
            if asof["details"]:
                out["vintage_details"] = asof["details"]
            if not asof["vintage"]["fully_exact"]:
                out["note"] = (
                    "历史回放不完整："
                    f"精确 {asof['vintage']['exact']} / 整段不可回放 "
                    f"{asof['vintage']['batch_unreplayable']} / 无历史 "
                    f"{asof['vintage']['vintage_unavailable']} / 当时不存在 "
                    f"{asof['vintage']['absent']}；不可回放的点未返回数值"
                )
            if asof["vintage"].get("evicted_by_retention"):
                # 「曾覆盖但按留存策略淘汰」≠「从未覆盖」——必须在返回体里说清楚，
                # 否则下游会把"这段序列被裁过"读成"这个源本来不覆盖这里"。
                out["note"] = (
                    (out.get("note") + "；" if out.get("note") else "")
                    + f"{asof['vintage']['evicted_by_retention']} 个点曾覆盖，"
                    "已按留存策略淘汰（见 vintage_details 中 evicted=true）"
                )
            if resolved:
                scoping.record_hit(s, resolved["name"], out["count"])
            out.update(_envelope(s, cid, out["points"], vintage=asof["vintage"]))
            return out
        if fill_gaps:
            from fd_open_data_mcp.fetch.gapfill import fill_gaps as _fill

            filled = _fill(s, cid, entity_type, entity_id, start, end)
            points = filled["points"]
            truncated = len(points) > MAX_SERIES_ROWS
            kept_points = points[-MAX_SERIES_ROWS:] if truncated else points
            out: dict = {
                "concept_id": cid, "entity_type": entity_type, "entity_id": entity_id,
                "start": start, "end": end, "count": len(kept_points),
                "points": kept_points,
                "gaps": filled["gaps"],
                "fill_attempted": filled["fill_attempted"],
                "fill_failed": filled["fill_failed"],
                "fingerprint": filled["fingerprint"],
            }
            if filled.get("note"):
                out["note"] = filled["note"]
            elif not points:
                out["note"] = ("no observations in this window and gap filling "
                               "added none — a coverage gap, not a failure")
            elif filled["gaps"]:
                out["note"] = ("window is still incomplete: " + ", ".join(
                    f"{g['start']}..{g['end']}" for g in filled["gaps"]
                ) + " — results are partial, not a complete series")
            elif truncated:
                out["note"] = (f"window holds more than {MAX_SERIES_ROWS} points; returned the most "
                               f"recent {MAX_SERIES_ROWS} — narrow the window for the rest")
            if resolved:
                scoping.record_hit(s, resolved["name"], len(points))
            out.update(_envelope(s, cid, kept_points, gaps=filled["gaps"],
                                 fill_failed=filled["fill_failed"]))
            return out

        truncated = len(rows) > MAX_SERIES_ROWS
        kept = rows[-MAX_SERIES_ROWS:] if truncated else rows
        points = [
            {"date": r.date, "value": _coerce_value(r.value),
             "unit": r.unit, "source_used": r.source_used,
             "granularity": getattr(r, "granularity", None) or "day"}
            for r in kept
        ]
        out = {
            "concept_id": cid, "entity_type": entity_type, "entity_id": entity_id,
            "start": start, "end": end, "count": len(points), "points": points,
        }
        notes: list[str] = []
        if not points:
            # A type label can be wrong while the data is there: the star-rated
            # survey stores one concept on country, province and city entities,
            # so a caller that names the wrong level reads zero rows and would
            # be told "coverage gap" — the coverage fact is really "your entity
            # label is not this entity's class". Read by landing in that case
            # (only when the entity's REAL class differs from what was asked,
            # so a genuine empty window is still reported as empty).
            landed = None
            if entity_id is not None and entity_type:
                landed = _real_entity_type(s, entity_id)
                if landed and landed != entity_type:
                    alt = read_cache_range(s, cid, landed, entity_id, start, end)
                    if alt:
                        kept = alt[-MAX_SERIES_ROWS:]
                        points = [
                            {"date": r.date, "value": _coerce_value(r.value),
                             "unit": r.unit, "source_used": r.source_used,
                             "granularity": getattr(r, "granularity", None) or "day"}
                            for r in kept
                        ]
            if points:
                out["count"] = len(points)
                out["points"] = points
                out["landed_entity_type"] = landed
                notes.append(
                    f"read by landing: entity {entity_id} is a {landed!r} entity, so its rows "
                    f"are stored as {landed!r} (the concept declares {concept.entity_type!r} "
                    f"and carries several levels); no rows exist under {entity_type!r}"
                )
            else:
                notes.append("no cached observations in this window — a coverage gap, "
                             "not a failure; no upstream fetch was attempted")
        elif truncated:
            notes.append(f"window holds more than {MAX_SERIES_ROWS} points; returned the most "
                         f"recent {MAX_SERIES_ROWS} — narrow the window for the rest")
        if excluded:
            # Same {start, end} shape as the gap-fill intervals, plus the reason:
            # these dates are not a position in time, so no window can hold them.
            out["gaps"] = [{"start": d, "end": d, "reason": reason}
                           for d, reason in excluded]
            notes.append("excluded stored date(s) with no calendar position: "
                         + ", ".join(sorted({d for d, _ in excluded}))
                         + " — reported here so the series is not silently short")

        # R8 (change: define-ingest-revision-and-coverage, decision 2C): the default
        # path used to report only dates that cannot be placed on a calendar. A
        # window that is merely *incomplete* — some fresh rows, some absent — looked
        # exactly like a complete one. That is the shape a consumer cannot question.
        # Now it declares requested/covered-or-missing alongside the points.
        #
        # Cost: `series_dates` is an index-only DISTINCT scan (decision 2C), not the
        # full-row read it used to be, so this does not turn the hot path into a
        # table read. Caliber stays honest: this path never dispatches upstream, so
        # `degraded` is false unless the coverage judgment itself fails.
        try:
            from fd_open_data_mcp.fetch.coverage import (
                _merge_intervals,
                coverage as _coverage,
            )
            from fd_open_data_mcp.fetch.gapfill import series_dates as _series_dates

            cov_entity_type = out.get("landed_entity_type") or entity_type
            if cov_entity_type and entity_id is not None:
                _dates = _series_dates(s, cid, cov_entity_type, entity_id)
                _cov = _coverage(_dates, start, end)
                # 覆盖区间必须按"这条观测代表哪段日历"折算：一条 `2019` 覆盖整年。
                # 此前直接拿 (d, d) 去合并，按年的串在 _merge_intervals 里
                # split("-") 就炸，整块被 except 吞成 "coverage unknown"。
                from fd_open_data_mcp.semantic.dates import (
                    observation_period as _obs_period,
                )

                _win = [_obs_period(start), _obs_period(end)]
                _win_lo = _win[0][0].isoformat() if _win[0] else start
                _win_hi = _win[1][1].isoformat() if _win[1] else end
                _spans = []
                for _d in _dates:
                    _per = _obs_period(_d)
                    if _per is None:
                        continue
                    _lo, _hi = _per[0].isoformat(), _per[1].isoformat()
                    if _lo <= _win_hi and _hi >= _win_lo:      # 日历相交，而非字典序包含
                        _spans.append((max(_lo, _win_lo), min(_hi, _win_hi)))
                out["coverage"] = {
                    "requested": [start, end],
                    "covered": [list(iv) for iv in _merge_intervals(_spans)],
                    "missing": [list(g) for g in _cov.gaps],
                    "known_empty": [list(g) for g in _cov.known_empty],
                    "complete": _cov.complete,
                }
                out["degraded"] = {"degraded": False, "reason": None,
                                   "sources_failed": []}
                if not _cov.complete:
                    notes.append("window is incomplete: "
                                 + ", ".join(f"{g[0]}..{g[1]}" for g in _cov.gaps)
                                 + " — results are partial, not a complete series")
        except Exception as exc:  # noqa: BLE001 - 声明失败不得让读取本身失败
            # 说"我不知道覆盖度"，而不是默认它完整。
            out["coverage"] = {"requested": [start, end], "covered": None,
                               "missing": None, "complete": None}
            out["degraded"] = {"degraded": True,
                               "reason": f"coverage could not be computed: {exc}",
                               "sources_failed": []}
            notes.append("coverage unknown: this read cannot prove it is complete")
        if notes:
            out["note"] = " | ".join(notes)
        if resolved:
            scoping.record_hit(s, resolved["name"], len(points))
        # partial_coverage uses the computed interval gaps when available;
        # otherwise the excluded-date gaps already in `out`.
        _cov = out.get("coverage") or {}
        _gaps = _cov.get("missing")
        if _gaps is None:
            _gaps = out.get("gaps")
        out.update(_envelope(s, cid, points, gaps=_gaps))
        return out
    finally:
        s.close()


def fetch(concept_id: int, entity_type: str, entity_id: int, date: str) -> dict:
    """Force a fetch for one (concept, entity, date), bypassing cache freshness."""
    from fd_open_data_mcp.refresh.runner import refresh_concept

    s = _session()
    try:
        return refresh_concept(s, concept_id, entity_type, entity_id, date)
    finally:
        s.close()



def price_series(
    entity_type: str,
    code: str,
    start: str,
    end: str,
    concepts: list[str] | None = None,
    source: str = "",
) -> dict:
    """Read a daily OHLCV price series by ontology identity (internal).

    Unlike ``read_series``, this is the trading-domain read path: it resolves
    entity/concept by ontology identity and reads the stored price family even
    when the public face marks it deprecated. Acquisition is behind pluggable
    acquirers (stored rows, then on-demand fetch when available); an unserved
    window is a gap, never a fabricated price.

    Args:
        entity_type: ontology entity type (stock, crypto, fund, index)
        code: entity code (AAPL, BTC, 600000)
        start: window start, inclusive (YYYY-MM-DD)
        end: window end, inclusive
        concepts: optional concept codes; defaults to the price family
        source: optional pinned source_used (default: most-rows source in window)
    """
    from fd_open_data_mcp.market_data.request import OntologyPriceService, PriceQuery

    s = _session()
    try:
        return OntologyPriceService(s).series(
            PriceQuery(
                entity_type=entity_type,
                code=code,
                start=start,
                end=end,
                concepts=tuple(concepts or ()),
                prefer_source=source,
            )
        )
    finally:
        s.close()


# ─── Crawl planning ─────────────────────────────────────────────────────────
def plan_crawl(
    concept_ids: list[int], entity_type: str,
    start: str | None = None, end: str | None = None,
    entity_ids: list[int] | None = None, frequency: str | None = None,
    since_last: bool = False,
    mode: str = "per_date",
) -> dict:
    """Plan a concept crawl -> CrawlPlan artifact (concepts in, methods out).

    Compiles desired concepts + entity scope + date range into a ranked, failover-aware
    CrawlPlan. Does not fetch. Unroutable concepts (no confirmed binding) and unmapped
    entities (no per-source identifier) are reported, not silently dropped.

    If ``since_last`` is True, the plan's ``date_range.start`` is derived from the minimum
    per-concept ``max(date)`` already in ``semantic_observations`` (incremental crawl).
    Either ``start`` or ``since_last`` must be provided. If both, ``start`` wins.
    ``end`` defaults to today if not provided.

    ``mode`` is ``per_date`` (one request per concept x entity x date) or ``series``
    (one request per concept x entity against a bulk_history endpoint; the pipeline
    explodes the returned frame). Series mode refuses concepts bound only to non-bulk
    functions.
    """
    import datetime as dt
    from fd_open_data_mcp.crawl.plan import DateRange, EntityScope
    from fd_open_data_mcp.crawl.planner import plan_crawl as _plan

    # Validation
    if not start and not since_last:
        raise ValueError("Either 'start' or 'since_last' must be provided")
    if not end:
        end = dt.date.today().isoformat()
    if start and since_last:
        since_last = False

    s = _session()
    try:
        plan = _plan(
            s, concept_ids,
            EntityScope(entity_type=entity_type, entity_ids=entity_ids or None),
            DateRange(start=start, end=end, frequency=frequency),
            since_last=since_last, mode=mode,
        )
        return plan.model_dump(mode="json")
    finally:
        s.close()


# ─── Scheduled refresh ──────────────────────────────────────────────────────
def generate_refresh_schedules() -> dict:
    """Generate cron schedules for concepts from their indicator_defs.frequency."""
    from fd_open_data_mcp.refresh.scheduler import generate_schedules

    s = _session()
    try:
        return generate_schedules(s)
    finally:
        s.close()


def list_schedules() -> list[dict]:
    """List all refresh schedules."""
    from fd_open_data_mcp.refresh.scheduler import list_schedules as _list

    s = _session()
    try:
        return _list(s)
    finally:
        s.close()


def run_schedule(schedule_id: int) -> dict:
    """Run one refresh schedule now (ranked-failover dispatch + execution record)."""
    from fd_open_data_mcp.refresh.runner import run_schedule as _run

    s = _session()
    try:
        return _run(s, schedule_id)
    finally:
        s.close()


def list_cnreport_rules(
    indicator: str | None = None, document_type: str | None = None,
    module: str | None = None, kind: str | None = None, limit: int = 100,
) -> dict:
    """Browse cn-report's extraction rules (llm_rules + script_rules)."""
    from fd_open_data_mcp.catalog.cnreport_rules import read_cnreport_rules

    rules, errors = read_cnreport_rules(None, indicator, document_type, module, kind, limit)
    return {"count": len(rules), "rules": rules, "errors": errors}


def enumerate_wbgapi_indicators(database: str | None = None) -> dict:
    """Enumerate all WDI indicators into columns + concepts + bindings (idempotent)."""
    from fd_open_data_mcp.catalog.wbgapi_enumerate import enumerate_wbgapi_indicators as _enum

    s = _session()
    try:
        return _enum(s, database)
    finally:
        s.close()


def register_discovered() -> dict:
    """Auto-discover + register manifests from entry points + a datasources/ dir."""
    from fd_open_data_mcp.catalog.register import discover_datasources

    s = _session()
    try:
        results = discover_datasources(s)
        return {"registered": results, "count": len(results)}
    finally:
        s.close()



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

    s = _session()
    try:
        # Authorized kinds come from the same catalog `capabilities` publishes
        # (`unified_surface.capabilities_kinds` delegates here too). Reading the
        # catalog through one function is what keeps the two tools agreeing.
        allowed = {k["kind"] for k in capabilities(scope)["kinds"]}
        try:
            hits = _ai_search_mod.ai_search(
                query=query, entity_type=None, limit=limit, include_values=False,
            )
        except RuntimeError as exc:
            # The semantic layer rides the optional [search] extra. A tool must
            # answer with an envelope — raising here surfaces as a transport
            # error to the MCP client instead of a usable diagnosis.
            return {"query": query, "kind_filter": kind, "matches": [],
                    "error": "semantic_search_unavailable", "detail": str(exc)}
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


@mcp.tool(name="list", annotations=annotations_for("list"))
def unified_list(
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
        from fd_open_data_mcp.models import Concept, Entity, SemanticObservation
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
            if kind == "observation":
                # `read` returns observation VALUES; `list` enumerates which
                # series are readable (concept × entity) so a caller can pick an
                # identity before asking for points. (S70 defect ②: this kind
                # used to fall through to `KIND_CONCEPTS[kind]` → KeyError.)
                from sqlalchemy import func as _sa_func

                q = (s.query(
                        SemanticObservation.concept_id,
                        SemanticObservation.entity_type,
                        SemanticObservation.entity_id,
                        _sa_func.count(SemanticObservation.id).label("row_count"),
                        _sa_func.min(SemanticObservation.date).label("first_date"),
                        _sa_func.max(SemanticObservation.date).label("last_date"),
                     )
                     .group_by(SemanticObservation.concept_id,
                               SemanticObservation.entity_type,
                               SemanticObservation.entity_id))
                if filters:
                    if filters.get("concept_id") is not None:
                        q = q.filter(SemanticObservation.concept_id == filters["concept_id"])
                    if filters.get("entity_type"):
                        q = q.filter(SemanticObservation.entity_type == filters["entity_type"])
                    if filters.get("entity_id") is not None:
                        q = q.filter(SemanticObservation.entity_id == filters["entity_id"])
                    if filters.get("source"):
                        q = q.filter(SemanticObservation.source_used == filters["source"])
                    if filters.get("start"):
                        q = q.filter(SemanticObservation.date >= filters["start"])
                    if filters.get("end"):
                        q = q.filter(SemanticObservation.date <= filters["end"])
                rows = (q.order_by(SemanticObservation.concept_id,
                                   SemanticObservation.entity_type,
                                   SemanticObservation.entity_id)
                        .offset(offset).limit(limit + 1).all())
                items = [{"concept_id": r.concept_id, "entity_type": r.entity_type,
                          "entity_id": r.entity_id, "row_count": r.row_count,
                          "first_date": r.first_date, "last_date": r.last_date}
                         for r in rows[:limit]]
            elif kind in KIND_CONCEPTS:
                prefix = KIND_CONCEPTS[kind][0]
                q = s.query(Concept).filter(Concept.deprecated.is_(False),
                                            Concept.code.like(prefix + "%"))
                rows = q.order_by(Concept.id).offset(offset).limit(limit + 1).all()
                items = [{"concept_id": c.id, "concept_code": c.code,
                          "entity_type": c.entity_type, "unit": c.unit,
                          "frequency": c.frequency} for c in rows[:limit]]
            else:
                return {"error": "unknown_kind", "kind": kind,
                        "available_kinds": [k["kind"] for k in caps["kinds"]]}
        truncated = len(rows) > limit
        return {"kind": kind, "items": items,
                "next_cursor": str(offset + limit) if truncated else None, "total": len(items)}
    finally:
        s.close()


@mcp.tool(name="get", annotations=annotations_for("get"))
def unified_get(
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

    identity = identity or {}
    # `identity_fields` are plain field names ("any one of these names a
    # record"), so they must not be treated as dicts — doing so raised
    # AttributeError on every kind (S70 defect ②). Kinds that need a specific
    # combination are listed in KIND_IDENTITY_REQUIRED (observation).
    from fd_open_data_mcp.unified_surface import required_identity_fields

    declared = list(kind_def.get("identity_fields") or [])
    fixed = required_identity_fields(kind_def)
    if fixed:
        missing = [f for f in fixed if identity.get(f) is None]
        if missing:
            return {"error": "missing_identity_field", "kind": kind,
                    "missing": missing, "required": fixed}
    elif not any(identity.get(f) is not None for f in declared):
        return {"error": "missing_identity_field", "kind": kind,
                "missing": declared, "required": [],
                "hint": f"pass at least one of {declared}"}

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
                             "name_zh": row.name_zh,
                             "metadata": getattr(row, "metadata_json", None)}}
        if kind == "observation":
            # Detail of ONE readable series (concept × entity): what `read` would
            # return values for, and what `coverage` would report ranges for.
            from fd_open_data_mcp.models import SemanticObservation

            cid = identity.get("concept_id")
            et = identity.get("entity_type")
            eid = identity.get("entity_id")
            rows = (s.query(SemanticObservation)
                    .filter(SemanticObservation.concept_id == cid,
                            SemanticObservation.entity_type == et,
                            SemanticObservation.entity_id == eid)
                    .all())
            if not rows:
                return {"error": "not_found", "kind": kind, "identity": identity}
            concept = s.get(Concept, cid)
            dates = sorted(r.date for r in rows if r.date)
            return {"kind": kind, "identity": identity,
                    "data": {"concept_id": cid,
                             "concept_code": getattr(concept, "code", None),
                             "entity_type": et, "entity_id": eid,
                             "row_count": len(rows),
                             "first_date": dates[0] if dates else None,
                             "last_date": dates[-1] if dates else None,
                             "unit": next((r.unit for r in rows if r.unit), None),
                             "granularities": sorted({r.granularity for r in rows if r.granularity}),
                             "sources": sorted({r.source_used for r in rows if r.source_used})}}
        if kind not in KIND_CONCEPTS:
            return {"error": "unknown_kind", "kind": kind}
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


@mcp.tool(name="read", annotations=annotations_for("read"))
def unified_read(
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

    # Imported here (not inside a branch) so every branch below shares one
    # binding — a later import would make `_num`/`KIND_CONCEPTS` local to the
    # whole function and unbind them for the branches above it.
    from fd_open_data_mcp.unified_surface import KIND_CONCEPTS, resolve_kind_identity, _num

    # For observation kind, delegate to the core read implementation
    if kind == "observation":
        from fd_open_data_mcp.db import get_database

        s = get_database().get_session()
        try:
            concept_id = identity.get("concept_id")
            entity_type = identity.get("entity_type")
            entity_id = identity.get("entity_id")
            f = filters or {}
            start = f.get("start")
            end = f.get("end")
            source = f.get("source")
            fill_gaps = f.get("fill_gaps", True)

            if not all([concept_id, entity_type, entity_id]):
                return {"error": "missing_identity_field", "kind": kind,
                        "required": ["concept_id", "entity_type", "entity_id"]}
            if not (start and end):
                from datetime import date as _date, timedelta
                today = _date.today()
                start = start or (today - timedelta(days=365)).isoformat()
                end = end or today.isoformat()

            # `fill_gaps` = read-through: stale or cold windows trigger one
            # ranked upstream fetch. Off (or a pinned source) reads cache only —
            # the offline/reproducible path. (S70 defect ②: this call passed
            # `start`/`end` as positional `dates`/`requested_date` and a
            # nonexistent `fill_gaps=` kwarg into `dispatch.read`.)
            if fill_gaps and not source:
                from fd_open_data_mcp.fetch.dispatch import read_range
                points = read_range(s, [concept_id], entity_type, entity_id,
                                    start, end)[concept_id]
            else:
                from fd_open_data_mcp.fetch.cache import read_cache_range
                rows = read_cache_range(s, concept_id, entity_type, entity_id,
                                        start, end, source=source)
                points = [{"date": r.date, "value": _num(r.value), "unit": r.unit,
                           "source_used": r.source_used,
                           "granularity": getattr(r, "granularity", None)}
                          for r in rows]
            sources = sorted({p["source_used"] for p in points if p.get("source_used")})
            return {"kind": kind, "identity": identity, "filters": filters,
                    "concept_id": concept_id, "entity_type": entity_type,
                    "entity_id": entity_id,
                    "points": points,
                    "provider": sources[0] if len(sources) == 1 else ("mixed" if sources else None),
                    "warnings": [] if points else [{"code": "empty_window"}],
                    "metadata": {"as_of": datetime.now(timezone.utc).isoformat(),
                                 "coverage_gaps": []}}
        finally:
            s.close()

    # For vertical kinds, resolve to canonical concepts and use the same
    # observation store + dispatch path as `observation`.
    if kind in ("concept", "entity"):
        # Catalog kinds carry no series: detail goes through `get`.
        return {"error": "no_series", "kind": kind,
                "hint": "concept/entity are catalog kinds — use get() for detail; "
                        "read() returns observation series (kind='observation' or a vertical kind)"}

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
        from fd_open_data_mcp.models import Concept, Entity, SemanticObservation
        from fd_open_data_mcp.unified_surface import KIND_CONCEPTS, resolve_kind_identity

        if kind in ("concept", "entity"):
            # Catalog kinds are point records, not series: coverage/freshness is
            # an observation-store property. Answer honestly instead of resolving
            # them as a vertical kind (S70 defect ②: KeyError: 'concept').
            model = Concept if kind == "concept" else Entity
            q = s.query(model)
            f = filters or {}
            if f.get("code"):
                q = q.filter(model.code == f["code"] if kind == "entity"
                             else model.code.like(f"%{f['code']}%"))
            if f.get("entity_type"):
                q = q.filter(model.entity_type == f["entity_type"])
            return {"kind": kind, "identity": identity, "filters": filters,
                    "coverage": {"applicable": False, "scope": "catalog",
                                 "row_count": q.count(), "covered": [], "missing": [],
                                 "complete": True, "latest_date": None,
                                 "source_count": 0, "sources": [],
                                 "note": "catalog kind — freshness applies to observations; "
                                         "call coverage(kind='observation', identity="
                                         "{concept_id, entity_type, entity_id}) for series coverage"}}

        if kind == "observation":
            ident = identity or {}
            fixed = ("concept_id", "entity_type", "entity_id")
            missing = [k for k in fixed if ident.get(k) is None]
            if missing:
                return {"error": "missing_identity_field", "kind": kind,
                        "missing": missing, "required": list(fixed),
                        "coverage": {"applicable": True, "complete": False,
                                     "requested": [(filters or {}).get("start"),
                                                   (filters or {}).get("end")]}}
            resolved = {"concept_id": ident["concept_id"],
                        "entity_type": ident["entity_type"],
                        "entity_id": ident["entity_id"]}
        else:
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
        warnings.append({"code": "partial_coverage", "gaps": [g for g in gaps]})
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
                     "coverage_gaps": [g for g in (gaps or [])]},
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
    """Composite ASGI app: /panel/* -> console panel, /scopes|/indicators ->
    scope REST face, everything else -> MCP.

    Both apps carry their own auth (panel gate vs MCP bearer); one uvicorn
    process serves both, so the console ships with zero extra deployments.
    Websocket scopes under /panel (the login-station observation relay,
    login-station-console 3.2) route to the panel too. The scope REST face
    (scope-rest-api) is a plain request/response JSON surface — no session
    semantics, so it never opens (or exhausts) MCP Streamable-HTTP sessions;
    it carries its own SCOPE_API_TOKEN bearer gate and only http scopes are
    forwarded (websockets fall through to MCP, as before). ``/mcp`` remains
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
    try:
        from fd_open_data_mcp.scope_rest import app as scope_rest_asgi
    except Exception:  # noqa: BLE001 - REST face optional at runtime
        scope_rest_asgi = None
    try:
        from fd_open_data_mcp.edge.rest import app as edge_rest_asgi
    except Exception:  # noqa: BLE001 - edge face optional at runtime
        edge_rest_asgi = None
    if panel_asgi is None and scope_rest_asgi is None and edge_rest_asgi is None:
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
        # Scope REST face (scope-rest-api): /scopes + /indicators prefixes,
        # http only — no MCP session opened, its own bearer gate applies.
        if (scope["type"] == "http" and scope_rest_asgi is not None
                and (scope["path"].startswith("/scopes")
                     or scope["path"].startswith("/indicators"))):
            await scope_rest_asgi(scope, receive, send)
            return
        # Edge face (provider-placement): pairing + observation delivery. Its
        # own key/token gates apply; no MCP session is opened.
        if (scope["type"] == "http" and edge_rest_asgi is not None
                and scope["path"].startswith("/edge")):
            await edge_rest_asgi(scope, receive, send)
            return
        await mcp_asgi(scope, receive, send)

    return composite


# ── cross-border merchant connector (内圈授权闸，add-crossborder-vertical-line 3.2) ──

CROSSBORDER_PLATFORMS: dict[str, dict[str, str]] = {
    "tiktok_shop": {"label": "TikTok Shop", "note": "first channel (2026-11 ruling)"},
    "amazon": {"label": "Amazon SP-API", "note": "second channel, deferred"},
    "temu": {"label": "Temu", "note": "catalog entity only"},
    "shein": {"label": "SHEIN", "note": "catalog entity only"},
}


def _merchant_auth_registry() -> dict[str, dict]:
    """Merchant grants from env; unset/invalid means nothing authorized yet."""
    import json as _json
    import os

    raw = os.environ.get("FD_CROSSBORDER_MERCHANT_AUTH_JSON", "").strip()
    if not raw:
        return {}
    try:
        data = _json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def crossborder_merchant_status(platform: str = "tiktok_shop") -> dict:
    """Report merchant-authorization status for a cross-border platform connector.

    The inner-ring data channel (store operations, platform bestsellers,
    after-sales reviews) is merchant-authorization-gated BY DESIGN: the
    connector reads platform OFFICIAL APIs only, with the merchant's explicit
    store authorization; scraping is out of contract (triage discipline:
    never reverse-engineer). Until a merchant completes authorization the
    tool answers with a structured ``unavailable (unauthorized)`` response —
    never an error object and never a silent empty list, so agents can report
    「不可得（未授权）」 verbatim.

    Authorized deployments register merchant grants via the
    ``FD_CROSSBORDER_MERCHANT_AUTH_JSON`` env ({"<platform>": {"authorized":
    true, "merchant_id": "...", "scopes": [...]}}); the same response shape
    then flips to ``authorized`` with the granted scopes.
    """
    key = (platform or "").strip().lower()
    meta = CROSSBORDER_PLATFORMS.get(key)
    if meta is None:
        return {
            "status": "unknown_platform",
            "platform": platform,
            "known_platforms": sorted(CROSSBORDER_PLATFORMS),
        }
    grant = _merchant_auth_registry().get(key) or {}
    if grant.get("authorized") is True:
        return {
            "status": "authorized",
            "platform": key,
            "label": meta["label"],
            "merchant_id": grant.get("merchant_id"),
            "scopes": grant.get("scopes") or [],
        }
    return {
        "status": "unavailable",
        "reason": "unauthorized",
        "platform": key,
        "label": meta["label"],
        "detail": "商家店铺授权前置（平台官方 API 通道，未授权不采集）——内圈数据不可得（未授权）",
        "first_channel": key == "tiktok_shop",
        "how_to_authorize": "店铺官方 API 授权凭据由部署方经 FD_CROSSBORDER_MERCHANT_AUTH_JSON 登记",
    }


def _apply_configured_face() -> str:
    """Trim the registered surface to the configured face (openspec: public-read-surface).

    Runs once at startup, BEFORE any transport opens. Selection happens at the
    registration layer on purpose: a call-time check would list a tool and then
    refuse every call, which misleads the visitor and leaks the tool name first.

    Absent/blank ``FD_OPEN_DATA_FACE`` means the historical behavior — every
    tool registered, nothing removed (byte-for-byte).
    """
    from fd_open_data_mcp.public_face import apply_face, resolve_face

    face = resolve_face()
    if face == "full":
        return face
    kept = apply_face(mcp, face)
    logging.getLogger(__name__).info(
        "open-data face %r active: %d tools registered", face, len(kept)
    )
    return face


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
    _apply_configured_face()

    if transport == "stdio":
        mcp.run()
        return

    import uvicorn

    uvicorn.run(_http_asgi(), host=host, port=port)


if __name__ == "__main__":
    main()
