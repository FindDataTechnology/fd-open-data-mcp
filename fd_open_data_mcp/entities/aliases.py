"""Alias resolution for stock entities registered twice.

An obsolete crawler registered the same listed company as two entities: the
bare native code (``300502``) and an alias ``code#<id>`` (``300502#5409``).
The alias side sometimes holds all the observations, so a read keyed on the
bare code used to come back empty.

The base code (everything before ``#``) is the identity of the real company.
Every reader that keys on an entity id must go through this module instead of
re-deriving the split, so the union is computed in exactly one place
(change ``merge-stock-entity-alias-twins``, task 1.1).

Writers use :func:`canonical_entity_id` so new rows land on the bare-code
entity and the twin does not keep growing.
"""
from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.orm import Session

_MEMO = "_fd_alias_siblings"


def base_code(code: str | None) -> str:
    """The real stock code: everything before the first ``#``."""
    return str(code or "").split("#", 1)[0].strip()


def _entity_code(session: Session, entity_type: str, entity_id: int) -> str | None:
    row = session.execute(
        text("SELECT code FROM entities WHERE id = :i AND entity_type = :t"),
        {"i": int(entity_id), "t": entity_type},
    ).first()
    return str(row[0]) if row and row[0] else None


def sibling_entity_ids(session: Session, entity_type: str, entity_id: int) -> list[int]:
    """All entity ids for the same real entity: the bare code plus its aliases.

    Returns ``[entity_id]`` when the entity is unknown or has no alias twins, so
    callers can always use the result as the read key set. Memoized on the
    session: point reads call this once per requested date.
    """
    memo = session.info.setdefault(_MEMO, {}) if getattr(session, "info", None) else {}
    key = (entity_type, int(entity_id))
    if key in memo:
        return memo[key]

    ids: list[int] = [int(entity_id)]
    code = _entity_code(session, entity_type, entity_id)
    if code:
        base = base_code(code)
        if base:
            rows = session.execute(
                text(
                    "SELECT id FROM entities WHERE entity_type = :t "
                    "AND (code = :base OR code LIKE :pat) ORDER BY id"
                ),
                {"t": entity_type, "base": base, "pat": f"{base}#%"},
            ).all()
            found = [int(r[0]) for r in rows]
            if found:
                ids = found
            if int(entity_id) not in ids:
                ids.insert(0, int(entity_id))
    memo[key] = ids
    return ids


def canonical_entity_id(session: Session, entity_type: str, entity_id: int) -> int:
    """The bare-code entity id for an alias; the id itself when already bare.

    Returns the original id when there is no bare-code sibling, so an alias
    that is the only entity keeps its data.
    """
    code = _entity_code(session, entity_type, entity_id)
    if not code:
        return int(entity_id)
    base = base_code(code)
    if not base or base == code:
        return int(entity_id)
    row = session.execute(
        text("SELECT id FROM entities WHERE entity_type = :t AND code = :base"),
        {"t": entity_type, "base": base},
    ).first()
    return int(row[0]) if row else int(entity_id)


def _name_key(name: str | None) -> str:
    """Company name with A-share risk-warning prefixes (``ST`` / ``*ST``) removed.

    Same rule as ``dashboards/build_restaurant_company_spec.py::_name_key``.
    """
    key = (name or "").strip()
    for prefix in ("*ST", "*st", "ST", "st"):
        if key.startswith(prefix):
            return key[len(prefix):].strip()
    return key


def sibling_entity_rows(
    session: Session, entity_type: str, entity_id: int, name_zh: str | None = None,
) -> list[dict]:
    """The alias twins of one entity, with a name-match disclosure flag.

    ``name_matches`` is a signal only, never an admission gate: a company that
    changed its name has a different name on the alias. The base code already
    proves it is the same listed company.
    """
    ids = [i for i in sibling_entity_ids(session, entity_type, entity_id)
           if i != int(entity_id)]
    if not ids:
        return []
    sql_ids = "(" + ",".join(str(int(i)) for i in ids) + ")"
    rows = session.execute(
        text(f"SELECT id, code, name_zh FROM entities WHERE id IN {sql_ids}")
    ).all()
    want = _name_key(name_zh)
    return [
        {"entity_id": int(r[0]), "code": str(r[1]), "name_zh": r[2] or "",
         "name_matches": _name_key(r[2]) == want}
        for r in rows
    ]

