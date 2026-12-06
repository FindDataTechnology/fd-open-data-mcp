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

# The three non-vertical kinds. They come from the ontology/observation store
# itself, not from a concept-code prefix, so every tool needs an explicit branch
# for them instead of a `KIND_CONCEPTS[kind]` lookup (S70 defect ②).
BASE_KINDS = ("concept", "entity", "observation")

# Identity required to name ONE record of a kind. `capabilities` declares
# `identity_fields` as plain field names meaning "any one of these identifies a
# record"; these are the kinds that need a specific combination instead.
# `observation` is a point of the (concept × entity) series, so all three keys
# are required — exactly the contract `read(kind="observation")` enforces.
KIND_IDENTITY_REQUIRED = {
    "observation": ("concept_id", "entity_type", "entity_id"),
}


def capabilities_kinds(scope: str | None = None):
    """Return the kind catalog visible to `scope`, from the single server source.

    Delegates to `server.capabilities(scope)` so `capabilities` and `discover`
    can never disagree about which kinds exist or how they are authorized.
    (S70 defect ①: this used to be a second, hand-maintained catalog taking no
    arguments, while `discover` called it as `capabilities_kinds(scope)`.)
    """
    from fd_open_data_mcp.server import capabilities

    return capabilities(scope)["kinds"]


def required_identity_fields(kind_def: dict) -> list[str]:
    """Identity field names that MUST be present for this kind.

    Returns `[]` for kinds where any one declared identity field is enough; the
    caller then falls back to "at least one of `identity_fields`".
    """
    return list(KIND_IDENTITY_REQUIRED.get(kind_def.get("kind")) or [])


def resolve_kind_identity(session, kind, identity, filters):
    """Resolve a kind + identity + filters to (concept_id, entity_type, entity_id).

    Reuses the canonical Concept/Entity tables and name resolution. Returns an
    error dict on failure, or the resolved identity on success.
    """
    from fd_open_data_mcp.models import Concept, Entity

    if kind not in KIND_CONCEPTS:
        return {"error": "unknown_kind", "kind": kind,
                "available_kinds": sorted(KIND_CONCEPTS)}

    prefix, default_entity_type, granularity, label = KIND_CONCEPTS[kind]
    f = filters or {}
    identity = identity or {}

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
