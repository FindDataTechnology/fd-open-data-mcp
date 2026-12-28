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
* vertical concept families (``yearbook_indicator``, ``gta_variable``, ...)
"""
from __future__ import annotations

import json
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
    "restaurant": ("restaurant.", "restaurant_"),
    "hotel": ("hotel.", "hotel_"),
    "flower": ("flower.", "flower_"),
}

BASE_KINDS: tuple[str, ...] = (
    "concept",
    "entity",
    "observation",
    "registry_entry",
    "relationship",
)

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
            "filters": KIND_FILTERS[kind],
            "identity": KIND_IDENTITY[kind],
        }
    if kind in KIND_CONCEPTS:
        return {
            "kind": kind,
            "filters": ["query", "code", "entity_type", "limit", "cursor"],
            "identity": ["concept_id", "code"],
        }
    return None


def all_kinds() -> list[str]:
    return list(BASE_KINDS) + sorted(KIND_CONCEPTS)


def capabilities_payload(scope: str | None = None) -> dict[str, Any]:
    """Describe the kinds, filters and identity keys this surface accepts."""
    kinds = [_kind_meta(k) for k in all_kinds()]
    out: dict[str, Any] = {
        "surface": "unified-data-mcp/v1",
        "tools": ["capabilities", "discover", "list", "get", "read", "coverage"],
        "kinds": [k for k in kinds if k],
        "notes": [
            "list/get return a cursor for pagination; read returns a points envelope.",
            "Use capabilities first when a kind or filter name is unknown.",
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
    unknown = sorted(set(filters) - set(meta["filters"]))
    if unknown:
        return {"error": "unknown_filter", "kind": kind, "filters": unknown,
                "supported": meta["filters"]}

    limit, offset = _limit(filters), _offset(filters)
    session = _session()
    try:
        if kind == "concept" or kind in KIND_CONCEPTS:
            q = session.query(Concept)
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
    session = _session()
    try:
        if kind == "concept" or kind in KIND_CONCEPTS:
            c = _resolve_concept(session, identity)
            if c is None:
                return {"error": "not_found", "kind": kind, "identity": identity}
            if kind in KIND_CONCEPTS and not _match_concept(c, kind):
                return {"error": "not_found", "kind": kind, "identity": identity,
                        "detail": "concept does not belong to this kind"}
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
    if kind not in ("observation",) and kind not in KIND_CONCEPTS:
        return {"error": "unsupported_read_kind", "kind": kind,
                "supported": ["observation"] + sorted(KIND_CONCEPTS)}

    session = _session()
    try:
        concept_id = identity.get("concept_id") or filters.get("concept_id")
        if concept_id is None and kind in KIND_CONCEPTS:
            code = identity.get("code")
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
    out = dict(result)
    out["matches"] = matches
    out["kind_filter"] = kind
    return out


def coverage_impl(kind: str | None = None, identity: dict[str, Any] | None = None,
                  filters: dict[str, Any] | None = None, scope: str | None = None) -> dict[str, Any]:
    """Coverage summary (aggregate by default; per identity when narrowed)."""
    identity = dict(identity or {})
    filters = dict(filters or {})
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