"""Backfill of concept family ownership (restore-concept-family-integrity 1.2)."""
from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from fd_open_data_mcp.models import Base, Concept, ConceptFamily
from fd_open_data_mcp.semantic.concepts import backfill_concept_families


def _session(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'backfill.db'}")
    Base.metadata.create_all(engine)
    return Session(engine)


def test_backfill_assigns_families_and_is_idempotent(tmp_path):
    session = _session(tmp_path)
    session.add(ConceptFamily(code="Existing"))
    session.add(Concept(code="price.close", entity_type="index",
                        concept_code=None, deprecated=False))
    session.add(Concept(code="kept", entity_type="country",
                        concept_code="Existing", deprecated=False))
    session.add(Concept(code="legacy", entity_type="country",
                        concept_code=None, deprecated=True))
    session.flush()

    first = backfill_concept_families(session)

    assert first["concepts_backfilled"] == 1
    assert [r["id"] for r in first["backfilled"]] == [
        session.query(Concept.id).filter_by(code="price.close").scalar()
    ]
    # The null-code concept now derives a family that exists as a row.
    concept = session.query(Concept).filter_by(code="price.close").one()
    assert concept.concept_code == "PriceClose"
    assert session.query(ConceptFamily).filter_by(code="PriceClose").count() == 1
    # Deprecated history is untouched.
    assert session.query(Concept).filter_by(code="legacy").one().concept_code is None

    second = backfill_concept_families(session)

    assert second["concepts_backfilled"] == 0
    assert second["families_created"] == 0
    session.close()


def test_backfill_materializes_every_declared_family(tmp_path):
    from fd_open_data_protocol.vocabulary import load_vocabulary

    session = _session(tmp_path)
    backfill_concept_families(session)

    materialized = {code for (code,) in session.query(ConceptFamily.code)}
    declared = {e.id for e in load_vocabulary().concept_families()}
    assert declared <= materialized
    session.close()
