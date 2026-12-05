"""Unified six-tool surface implementation helpers.

All vertical reads route through the existing ontology concepts and observation
store: a `kind` resolves to a concept code pattern, entity type, and date
granularity; the same `fetch.dispatch` path serves every kind. This keeps the
six-tool surface self-contained (no dependency on business-mcp package) and
uses the canonical data store that all crawlers write into.
"""
from __future__ import annotations

from decimal import Decimal


def _num(v):
    if v is None or isinstance(v, (int, float)):
        return v
    if isinstance(v, Decimal):
        return float(v)
    try:
        return float(v)
    except (TypeError, ValueError):
        return v


# kind -> (concept_code_prefix, entity_type, granularity, label)
KIND_CONCEPTS = {
    "yearbook_indicator": ("yearbook.", "region", "yearly", "Yearbook Indicator"),
    "city_wage": ("wage.average.", "city", "yearly", "City Wage"),
    "wb_indicator": ("wb.", "country", "yearly", "World Bank Indicator"),
    "gta_variable": ("gta.", "firm", "yearly", "GTA Variable"),
    "city_variable": ("city.", "city", "yearly", "City Variable"),
    "restaurant": ("restaurant.", "company", "point", "Restaurant Data"),
    "hotel": ("hotel.", "company", "point", "Hotel Data"),
    "flower": ("flower.", "company", "point", "Flower Data"),
}


def capabilities_kinds():
    """Return the static kind catalog used by all six tools."""
    # Imported lazily to avoid circular imports
    from fd_open_data_mcp.server import mcp  # noqa: F401

    base = [
        {
            "kind": "concept",
            "label": "Ontology Concept",
            "identity_fields": ["concept_id", "code", "entity_type", "measure", "unit", "frequency"],
            "filters": [
                {"name": "code", "type": "string", "required": False},
                {"name": "entity_type", "type": "string", "required": False},
                {"name": "measure", "type": "string", "required": False},
                {"name": "unit", "type": "string", "required": False},
                {"name": "frequency", "type": "string", "required": False},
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
                {"name": "entity_type", "type": "string", "required": False},
                {"name": "code", "type": "string", "required": False},
                {"name": "name", "type": "string", "required": False},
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
                {"name": "concept_id", "type": "integer", "required": True},
                {"name": "entity_type", "type": "string", "required": True},
                {"name": "entity_id", "type": "integer", "required": True},
                {"name": "start", "type": "string", "required": False},
                {"name": "end", "type": "string", "required": False},
                {"name": "source", "type": "string", "required": False},
                {"name": "fill_gaps", "type": "boolean", "required": False, "default": True},
            ],
            "returns": ["concept_id", "entity_type", "entity_id", "date", "value", "unit", "source_used", "granularity"],
            "granularity": "series",
            "authorization": "public",
            "source_types": ["akshare", "yfinance", "polygon", "edgar", "wbgapi", "cn_report", "cn_gov", "datacommons", "cn_wage", "internal"],
        },
    ]

    vertical = []
    for kind, (prefix, entity_type, granularity, label) in KIND_CONCEPTS.items():
        commercial = kind not in ("restaurant", "hotel", "flower")
        vertical.append({
            "kind": kind,
            "label": label,
            "identity_fields": ["concept_id", "entity_type", "entity_id"],
            "filters": [
                {"name": "concept_code", "type": "string", "required": False, "description": f"Concept code (prefix {prefix!r})"},
                {"name": "entity_name", "type": "string", "required": False, "description": f"Entity name/code (type {entity_type})"},
                {"name": "start", "type": "string", "required": False},
                {"name": "end", "type": "string", "required": False},
            ],
            "returns": ["concept_id", "concept_code", "date", "value", "unit", "source_used"],
            "granularity": granularity,
            "authorization": "commercial" if commercial else "public",
            "source_types": [prefix.rstrip(".")],
        })
    return base + vertical


def resolve_kind_identity(session, kind, identity, filters):
    """Resolve a kind + identity + filters to (concept_id, entity_type, entity_id).

    Reuses the canonical Concept/Entity tables and name resolution. Returns an
    error dict on failure, or None on success (writes result into `out`).
    """
    from fd_open_data_mcp.models import Concept, Entity

    prefix, default_entity_type, granularity, label = KIND_CONCEPTS[kind]
    f = filters or {}

    concept_code = f.get("concept_code") or identity.get("concept_code") or identity.get("code")
    entity_name = f.get("entity_name") or identity.get("entity_name") or identity.get("code")

    # Find concept by code prefix
    q = session.query(Concept).filter(Concept.deprecated.is_(False))
    if concept_code:
        if not concept_code.startswith(prefix):
            concept_code = prefix + concept_code
        q = q.filter(Concept.code == concept_code)
    else:
        q = q.filter(Concept.code.like(prefix + "%"))
    concept = q.first()
    if concept is None:
        return {"error": "concept_not_found", "kind": kind, "concept_code": concept_code,
                "hint": f"Use list(kind='{kind}') to discover available concept codes"}

    entity_type = concept.entity_type or default_entity_type
    entity = None
    if entity_name:
        entity = (session.query(Entity)
                  .filter(Entity.entity_type == entity_type)
                  .filter((Entity.code == str(entity_name)) | (Entity.name_zh == str(entity_name)))
                  .first())
        if entity is None:
            return {"error": "entity_not_found", "kind": kind, "entity_type": entity_type,
                    "entity_name": entity_name}
    else:
        # Pick first entity with data for this concept
        entity = (session.query(Entity)
                  .filter(Entity.entity_type == entity_type)
                  .first())
        if entity is None:
            return {"error": "no_entities", "kind": kind, "entity_type": entity_type}

    return {"concept_id": concept.id, "entity_type": entity_type, "entity_id": entity.id,
            "concept_code": concept.code}
