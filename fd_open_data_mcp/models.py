"""SQLAlchemy models for the fd-open-data-mcp ontology store.

Layered schema:

  Catalog (imported from fd-* registries + upstream scan):
    sources, functions, columns (model class FunctionColumn)

  Semantic layer:
    concept_families    (the small curated vocabulary: fd:GDP, fd:Population,
                         ... materialized from the protocol's concepts.yaml)
    concepts            (the Variables - a family qualified by entity_type,
                         measure, unit, frequency; canonical identity is the
                         five-tuple code + entity_type + measure + unit + frequency)
    concept_bindings    (physical column -> concept; confidence + provenance)
    concept_mappings    (concept -> external vocabulary term; SKOS relation)

  Entity identity:
    entity_source_identifiers  (entity -> per-source identifier)

  Ranking:
    source_rankings     (per source x concept: quality, accessibility, freshness-fit)

  Runtime:
    semantic_observations  (read-through concept-keyed cache)
    fetch_log, schedules, executions
"""
from __future__ import annotations

import os
from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    PrimaryKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
    true,
)
from sqlalchemy.dialects.postgresql import JSONB as _PG_JSONB
from sqlalchemy.orm import declarative_base, relationship

Base = declarative_base()

# Postgres stores JSONB; SQLite (unit tests) can't compile that type, so the
# shared alias degrades to generic JSON there. One instance reused across
# columns is fine — Column copies the type on attach.
JSONB = _PG_JSONB().with_variant(JSON(), "sqlite")

# Postgres platform tables key on BIGSERIAL/bigint; SQLite only autoincrements
# a column declared INTEGER PRIMARY KEY, so the shared alias degrades there
# (same with_variant trick as JSONB above).
Bigint = BigInteger().with_variant(Integer(), "sqlite")


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Source(Base):
    __tablename__ = "sources"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(64), unique=True, nullable=False, index=True)
    label = Column(String(128), nullable=False)
    description = Column(String, nullable=True)
    url = Column(String(512), nullable=True)
    scanner_version = Column(String(32), nullable=True)
    # Provider-plane declarations (unify-data-provider-plane). Defaults keep
    # every existing row on the pre-change behavior (in-process, platform key).
    placement = Column(String(8), nullable=False, default="cloud", server_default="cloud")
    credential = Column(String(8), nullable=False, default="hub", server_default="hub")
    provider_kind = Column(String(16), nullable=False, default="data", server_default="data")
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)

    functions = relationship("Function", back_populates="source", cascade="all, delete-orphan")

    def toDict(self) -> dict:
        return {
            "name": self.name, "label": self.label, "description": self.description,
            "url": self.url, "scanner_version": self.scanner_version,
            "placement": self.placement, "credential": self.credential,
            "provider_kind": self.provider_kind,
        }


class ProviderCredential(Base):
    """A caller's own key for one provider (BYOK; provider-credential-binding).

    ``ciphertext`` is an AES-256-GCM envelope — never a plaintext key. The
    unique key is ``(caller_key, provider_name)``: one caller's key is
    invisible to another caller and to the hub's shared env credential.
    """

    __tablename__ = "provider_credentials"
    __table_args__ = (
        UniqueConstraint("caller_key", "provider_name", name="uq_provider_credential"),
    )

    id = Column(Bigint, primary_key=True, autoincrement=True)
    caller_key = Column(String(255), nullable=False, index=True)
    provider_name = Column(String(128), nullable=False)
    ciphertext = Column(Text, nullable=False)
    created_at = Column(DateTime, nullable=False, default=_now)
    updated_at = Column(DateTime, nullable=False, default=_now, onupdate=_now)


class EdgePairingToken(Base):
    """One-time token a customer-side edge runner redeems for a long key."""

    __tablename__ = "edge_pairing_tokens"

    id = Column(Bigint, primary_key=True, autoincrement=True)
    token_hash = Column(String(64), unique=True, nullable=False, index=True)
    label = Column(String(128), nullable=True)
    # Provider this token may be exchanged for. Binding is carried into the key
    # and enforced on the write path; NULL only exists on pre-binding rows.
    provider_name = Column(String(128), nullable=True, index=True)
    expires_at = Column(DateTime, nullable=True)
    used_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=_now)


class EdgeConnectorKey(Base):
    """Long-lived edge runner key; revocation is checked on every request."""

    __tablename__ = "edge_connector_keys"

    id = Column(Bigint, primary_key=True, autoincrement=True)
    key_hash = Column(String(64), unique=True, nullable=False, index=True)
    label = Column(String(128), nullable=True)
    # The only provider this key may deliver for. NULL (legacy) writes fail closed.
    provider_name = Column(String(128), nullable=True, index=True)
    revoked_at = Column(DateTime, nullable=True)
    last_seen_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=_now)


class EdgeProviderState(Base):
    """Last delivery outcome for one edge provider.

    Lets the hub tell "the runner reported and there is no value in this period"
    from "the runner never got here / could not reach the customer data" — an
    empty observation list alone cannot.
    """

    __tablename__ = "edge_provider_state"

    id = Column(Bigint, primary_key=True, autoincrement=True)
    provider_name = Column(String(128), unique=True, nullable=False, index=True)
    last_outcome = Column(String(32), nullable=True)  # ok | no_data | edge_unreachable | write_failed
    last_error = Column(Text, nullable=True)
    last_seen_at = Column(DateTime, nullable=True)


class Function(Base):
    __tablename__ = "functions"
    __table_args__ = (UniqueConstraint("source_id", "command", name="uq_source_function"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    source_id = Column(Integer, ForeignKey("sources.id", ondelete="CASCADE"), nullable=False, index=True)
    command = Column(String(255), nullable=False, index=True)
    category = Column(String(255), nullable=True)
    description = Column(String, nullable=True)
    parameters = Column(JSON, nullable=True)
    verified = Column(Boolean, nullable=False, default=True)
    scanner_mode = Column(String(32), nullable=False, default="upstream-curated")
    frequency = Column(String(32), nullable=True)  # daily/weekly/monthly/yearly/irregular/unknown
    real_sources = Column(JSONB, nullable=True)  # real data sources this function calls
    bulk_history = Column(Boolean, nullable=False, default=False)  # one call returns the full dated series (series-mode crawl)
    # fix-silent-zero-yield-crawls: one call returns the full entity cross-section
    # for a single date (snapshot planning — one request instead of one per entity)
    bulk_snapshot = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)

    source = relationship("Source", back_populates="functions")
    columns = relationship("FunctionColumn", back_populates="function", cascade="all, delete-orphan", lazy="selectin")

    def get_primary_real_source(self) -> Optional[dict]:
        """Get the primary real source (priority=0) or None if not declared."""
        if not self.real_sources:
            return None
        # Sort by priority and return the first one
        sorted_sources = sorted(self.real_sources, key=lambda x: x.get("priority", 0))
        return sorted_sources[0] if sorted_sources else None

    def toDict(self) -> dict:
        return {
            "command": self.command, "category": self.category, "description": self.description,
            "parameters": self.parameters or [], "verified": self.verified,
            "scanner_mode": self.scanner_mode, "frequency": self.frequency,
            "real_sources": self.real_sources, "bulk_history": self.bulk_history,
            "bulk_snapshot": self.bulk_snapshot,
            "columns": [c.toDict() for c in self.columns] if self.columns else [],
        }


class FunctionColumn(Base):
    """A physical output column of a function. Table name is `columns`.

    Class is named FunctionColumn (not Column) to avoid shadowing
    sqlalchemy.Column, which is used throughout this module.
    """

    __tablename__ = "columns"
    __table_args__ = (UniqueConstraint("function_id", "name", name="uq_function_column"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    function_id = Column(Integer, ForeignKey("functions.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(255), nullable=False)
    type = Column(String(64), nullable=True)
    description = Column(String, nullable=True)
    meaning = Column(String, nullable=False, default="unknown")  # unknown when desc is "-" / empty
    semantic_type = Column(String(64), nullable=True)  # hint from source (e.g. cn-gov: title/date/url/category)
    frequency = Column(String(32), nullable=True)  # column-level cadence; defaults to the function's
    datasource = Column(String(64), nullable=True)  # column-level source; defaults to the function's (composite cols)
    created_at = Column(DateTime, default=_now)

    function = relationship("Function", back_populates="columns")

    def toDict(self) -> dict:
        return {
            "name": self.name, "type": self.type, "description": self.description,
            "meaning": self.meaning, "semantic_type": self.semantic_type,
            "frequency": self.frequency, "datasource": self.datasource,
        }


class ConceptFamily(Base):
    """A concept family — the first level of the two-level concept model.

    Materialized from the protocol vocabulary's ``concepts.yaml``. Variables in
    ``concepts`` reference a family by ``concept_code``; the reference is loose
    (no hard FK) because derived families may lag the vocabulary.
    """
    __tablename__ = "concept_families"

    id = Column(Integer, primary_key=True, autoincrement=True)
    code = Column(String(128), unique=True, nullable=False, index=True)
    name_en = Column(String(255), nullable=True)
    name_zh = Column(String(255), nullable=True)
    description = Column(String, nullable=True)
    value_type = Column(String(32), nullable=True)   # currency/count/ratio/index/text/date/duration
    unit_type = Column(String(32), nullable=True)    # currency/count/percent/index/none
    dimensions = Column(JSONB, nullable=True)        # qualifier ids that apply to this family
    uri = Column(String(512), nullable=True)         # https://schema.finddata.tech/concept/<code>
    deprecated = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, default=_now)

    def toDict(self) -> dict:
        return {
            "id": self.id, "code": self.code, "name_en": self.name_en,
            "name_zh": self.name_zh, "description": self.description,
            "value_type": self.value_type, "unit_type": self.unit_type,
            "dimensions": self.dimensions, "uri": self.uri,
            "deprecated": self.deprecated,
        }


class Concept(Base):
    __tablename__ = "concepts"
    __table_args__ = (
        UniqueConstraint("code", "entity_type", "measure", "unit", "frequency", name="uq_concept_identity"),
        # 0019 建的部分索引：只索引"已声明"的行（待补清单查 IS NULL，那个方向不需要索引）。
        # 不在这里声明 = `alembic check` 每轮要求把它删掉（迁移建了、模型没有），CI 的
        # schema 门从 0019 落地起就一直红在这里。
        Index("ix_concepts_finalize_grace", "finalize_grace_days",
              postgresql_where=text("finalize_grace_days IS NOT NULL")),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    code = Column(String(128), nullable=False, index=True)
    name_en = Column(String(255), nullable=True)
    name_zh = Column(String(255), nullable=True)
    category = Column(String(255), nullable=True)
    unit = Column(String(64), nullable=True)
    measure = Column(String(64), nullable=True, default="")  # statistical method/basis: nominal_current/real_constant/ppp/per_capita/growth
    frequency = Column(String(32), nullable=False, default="unknown")
    entity_type = Column(String(32), nullable=False)  # country/city/stock/fund/bond/index/future/crypto/organization/industry
    concept_code = Column(String(128), nullable=True, index=True)  # -> concept_families.code
    source = Column(String(64), nullable=True)  # origin indicator_def source
    verified = Column(Boolean, nullable=False, default=True)
    deprecated = Column(Boolean, nullable=False, default=False)  # retired duplicate; excluded from discovery + dispatch
    # 定型窗口覆盖（make-observation-vintage-readable）：NULL = 未声明，由 fetch/finalization.py
    # 的粒度默认兜底并进巡检待补清单。>0 = 在该粒度的**周期基数**上追加天数——年度的基数是
    # 次年末，故 0 表示"次年整年可修订、第三年元旦定型"，不是"跨年即定型"。
    # 刻意不给 server_default：有默认值会让"未声明"与"声明为 0"变成同一件事。
    finalize_grace_days = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=_now)

    bindings = relationship("ConceptBinding", back_populates="concept", cascade="all, delete-orphan")
    mappings = relationship("ConceptMapping", back_populates="concept", cascade="all, delete-orphan")

    def toDict(self) -> dict:
        return {
            "id": self.id, "code": self.code, "name_en": self.name_en, "name_zh": self.name_zh,
            "category": self.category, "unit": self.unit, "measure": self.measure,
            "frequency": self.frequency, "concept_code": self.concept_code,
            "entity_type": self.entity_type, "source": self.source, "verified": self.verified,
            "deprecated": self.deprecated,
        }


class ConceptBinding(Base):
    __tablename__ = "concept_bindings"
    __table_args__ = (UniqueConstraint("concept_id", "column_id", name="uq_concept_column"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    concept_id = Column(Integer, ForeignKey("concepts.id", ondelete="CASCADE"), nullable=False, index=True)
    column_id = Column(Integer, ForeignKey("columns.id", ondelete="CASCADE"), nullable=False, index=True)
    confidence = Column(Float, nullable=False, default=0.0)
    provenance = Column(String(32), nullable=False, default="llm")  # llm/manual/sample-confirmed
    reviewed = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, default=_now)

    concept = relationship("Concept", back_populates="bindings")
    column = relationship("FunctionColumn")

    def toDict(self) -> dict:
        return {
            "id": self.id, "concept_id": self.concept_id, "column_id": self.column_id,
            "confidence": self.confidence, "provenance": self.provenance, "reviewed": self.reviewed,
        }


class ConceptMapping(Base):
    """A Variable <-> external-vocabulary-term assertion (the crosswalk).

    Same propose-and-confirm governance as ``ConceptBinding``: confidence,
    provenance, and a review flag. ``relation`` is restricted to the SKOS
    mapping properties (see ``fd_open_data_protocol.vocabulary.RELATION_TYPES``).
    """
    __tablename__ = "concept_mappings"
    __table_args__ = (
        UniqueConstraint("concept_id", "vocabulary", "term", "relation", name="uq_concept_mapping"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    concept_id = Column(Integer, ForeignKey("concepts.id", ondelete="CASCADE"), nullable=False, index=True)
    vocabulary = Column(String(64), nullable=False, index=True)  # datacommons/worldbank/wikidata/xbrl-us-gaap/sdmx
    term = Column(String(255), nullable=False, index=True)       # the external identifier or code
    relation = Column(String(16), nullable=False)                # exact/close/broader/narrower/related
    confidence = Column(Float, nullable=False, default=0.0)
    provenance = Column(String(32), nullable=False, default="manual")  # registry/manual/llm
    reviewed = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, default=_now)

    concept = relationship("Concept", back_populates="mappings")

    def toDict(self) -> dict:
        return {
            "id": self.id, "concept_id": self.concept_id, "vocabulary": self.vocabulary,
            "term": self.term, "relation": self.relation, "confidence": self.confidence,
            "provenance": self.provenance, "reviewed": self.reviewed,
        }


class EntitySourceIdentifier(Base):
    __tablename__ = "entity_source_identifiers"
    __table_args__ = (
        UniqueConstraint("entity_type", "entity_id", "source", name="uq_entity_source"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    entity_type = Column(String(32), nullable=False)  # country/city/stock/industry
    entity_id = Column(Integer, nullable=False)       # logical FK into fd-entities-indicators tables
    source = Column(String(64), nullable=False)       # akshare/yfinance/worldbank/...
    identifier = Column(String(255), nullable=False)  # the per-source symbol/code
    created_at = Column(DateTime, default=_now)

    def toDict(self) -> dict:
        return {
            "entity_type": self.entity_type, "entity_id": self.entity_id,
            "source": self.source, "identifier": self.identifier,
        }


# --- Entity Graph (Phase 2: add-entity-graph-vector-search) ------------------------

class Entity(Base):
    """Unified entity registry for all entity types.

    Stores companies, stocks, countries, cities, industries as a single table
    with entity_type discriminator. The graph edges go via entity_relationships.
    """
    __tablename__ = "entities"

    id = Column(Integer, primary_key=True, autoincrement=True)
    entity_type = Column(String(32), nullable=False, index=True)
    code = Column(String(128), nullable=False)
    name_en = Column(String(255), nullable=True)
    name_zh = Column(String(255), nullable=True)
    metadata_json = Column(JSONB, nullable=True)
    updated_at = Column(DateTime, default=_now, onupdate=_now)

    __table_args__ = (
        UniqueConstraint("entity_type", "code", name="uq_entity_type_code"),
    )

    def toDict(self) -> dict:
        return {
            "id": self.id, "entity_type": self.entity_type, "code": self.code,
            "name_en": self.name_en, "name_zh": self.name_zh,
            "metadata": self.metadata_json, "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class EntityRelationship(Base):
    """Entity-to-entity relationships with temporal validity.

    Supports any relation type (listed_as, operates_in, located_in, member_of, etc.).
    Temporal columns allow tracking changes over time.
    """
    __tablename__ = "entity_relationships"

    id = Column(Integer, primary_key=True, autoincrement=True)
    source_id = Column(Integer, ForeignKey("entities.id", ondelete="CASCADE"), nullable=False, index=True)
    relation_type = Column(String(64), nullable=False, index=True)
    target_id = Column(Integer, ForeignKey("entities.id", ondelete="CASCADE"), nullable=False, index=True)
    valid_from = Column(DateTime, nullable=True)
    valid_to = Column(DateTime, nullable=True)
    metadata_json = Column(JSONB, nullable=True)
    created_at = Column(DateTime, default=_now)

    __table_args__ = (
        UniqueConstraint("source_id", "relation_type", "target_id", "valid_from", name="uq_rel_edges"),
    )

    def toDict(self) -> dict:
        return {
            "id": self.id, "source_id": self.source_id, "relation_type": self.relation_type,
            "target_id": self.target_id,
            "valid_from": self.valid_from.isoformat() if self.valid_from else None,
            "valid_to": self.valid_to.isoformat() if self.valid_to else None,
            "metadata": self.metadata_json,
        }


class SourceRanking(Base):
    __tablename__ = "source_rankings"
    __table_args__ = (UniqueConstraint("source", "concept_id", name="uq_source_concept_rank"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    source = Column(String(64), nullable=False, index=True)
    concept_id = Column(Integer, ForeignKey("concepts.id", ondelete="CASCADE"), nullable=False, index=True)
    quality = Column(Float, nullable=False, default=0.5)
    accessibility = Column(Float, nullable=False, default=0.5)
    freshness_fit = Column(Float, nullable=False, default=0.5)  # request-dependent; neutral default
    fetch_count = Column(Integer, nullable=False, default=0)
    fail_count = Column(Integer, nullable=False, default=0)
    updated_at = Column(DateTime, default=_now, onupdate=_now)

    def toDict(self) -> dict:
        return {
            "source": self.source, "concept_id": self.concept_id,
            "quality": self.quality, "accessibility": self.accessibility,
            "freshness_fit": self.freshness_fit,
            "fetch_count": self.fetch_count, "fail_count": self.fail_count,
        }


class SemanticObservation(Base):
    __tablename__ = "semantic_observations"
    __table_args__ = (
        # granularity (day|month|year) in the key: a monthly observation of a period
        # and a daily observation of a day inside it are DISTINCT rows, so
        # ON CONFLICT DO NOTHING never silently drops one cadence for another
        # (previously granularity was encoded in the day value: 12-31 / 01 / every day).
        # source_used in the key (add-multi-source-observations): two sources' values
        # for the same point coexist — never merged or overwritten across sources;
        # reads pick the preferred source at query time via source_rankings.
        UniqueConstraint("concept_id", "entity_type", "entity_id", "date", "granularity",
                         "source_used", name="uq_sem_obs"),
        # 注：0013 建的写入闸 `semantic_observations_date_shape_check` **刻意不在此声明**。
        # 它是 PG 正则（`~`）+ NOT VALID，而 sqlite 测试库是 `create_all` 建表，
        # `~` 在 sqlite 上是语法错误（实测 test_vocabulary_conformance 挂 4 条）。
        # 归属走 alembic/env.py 的 _CONTRACT_CHECK_CONSTRAINTS（与 pgvector 列同一处理），
        # 否则 `alembic check` 每轮都要求删掉它。
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    concept_id = Column(Integer, ForeignKey("concepts.id", ondelete="CASCADE"), nullable=False, index=True)
    entity_type = Column(String(32), nullable=False)
    entity_id = Column(Integer, nullable=False)
    date = Column(String(64), nullable=False)  # canonical YYYY-MM-DD (year->12-31, month->01)
    # server_default so raw-SQL writers (tests, migrate) get 'day' too — mirrors the
    # migration's `NOT NULL DEFAULT 'day'`. day | month | year.
    granularity = Column(String(8), nullable=False, default="day", server_default="day")
    value = Column(String(255), nullable=True)
    unit = Column(String(64), nullable=True)
    source_used = Column(String(64), nullable=False)
    # index=True mirrors alembic 0013's explicit create_index(
    # "ix_semantic_observations_fetched_at") — the panel's staleness checks scan
    # by fetched_at. It was never declared here, so `alembic check` reported a
    # standing remove_index drift and the Build Check schema job stayed red.
    fetched_at = Column(DateTime, nullable=False, default=_now, index=True)
    # 首次写入时点：DB 在 INSERT 时填 now()，upsert 的 ON CONFLICT DO UPDATE
    # 不碰它，所以它不随重取/修订 bump。vintage 回放用它证明「该点当时是否已存在」
    # （fetched_at 会被幂等重取推后，不能当首次写入用）。历史行迁移时不回填 → NULL，
    # 读路径据此诚实报 vintage_unavailable，不拿猜测冒充证据。
    first_seen_at = Column(DateTime, nullable=True, server_default=func.now())
    # Derived partition bucket 'YYYY-MM' (add-data-stream-engine task 2.2):
    # computed from date by fd_open_data_mcp.semantic.dates.obs_month_of —
    # NEVER hand-maintained. NULL = unmappable (sentinels) → the default
    # partition once monthly RANGE partitions exist (task 2.6).
    # Since alembic 0022 the derivation is enforced IN THE DATABASE (trigger
    # trg_sem_obs_month, BEFORE INSERT OR UPDATE): the crawler image installs
    # this package from PyPI, so "every write site computes it" could not be
    # relied on — 22,214 of 945,379 rows were NULL as of 2026-11-12. Write-site
    # calls to obs_month_of are kept because SQLite test DBs have no trigger.
    obs_month = Column(String(7), nullable=True)

    def toDict(self) -> dict:
        return {
            "concept_id": self.concept_id, "entity_type": self.entity_type,
            "entity_id": self.entity_id, "date": self.date,
            "granularity": self.granularity, "value": self.value,
            "unit": self.unit, "source_used": self.source_used,
            "fetched_at": self.fetched_at.isoformat() if self.fetched_at else None,
        }


class ObservationRevision(Base):
    """定型前修订的留痕（define-ingest-revision-and-coverage）。

    ``semantic_observations`` 只保留当前值；每次覆写前的旧值落在这里。
    两种形态：

    * ``revision_kind='overwrite'``：单点修订，带 ``old_value`` / ``new_value``。
    * ``revision_kind='batch'``：整段修订（如分红后前复权序列整体重写），
      记 ``batch_id`` + ``range_start``/``range_end`` + ``point_count``，逐点旧值不存。

    只追加：不更新、不删除（保留期清理是唯一删除路径，且须显式配置）。
    """

    __tablename__ = "observation_revisions"
    __table_args__ = (
        CheckConstraint("revision_kind IN ('overwrite','batch','pruned')",
                        name="ck_obs_revision_kind"),
        Index("ix_obs_revision_coord", "concept_id", "entity_type", "entity_id",
              "date", "granularity"),
        Index("ix_obs_revision_batch", "batch_id"),
        Index("ix_obs_revision_time", "revised_at"),
    )

    # Bigint（= Bigint().with_variant(Integer, "sqlite")）：SQLite 只有
    # INTEGER PRIMARY KEY 才自增，Postgres 侧仍是 bigserial 口径。
    id = Column(Bigint, primary_key=True, autoincrement=True)
    concept_id = Column(Integer, nullable=False)
    entity_type = Column(String(32), nullable=False)
    entity_id = Column(Integer, nullable=False)
    date = Column(String(64), nullable=False)
    granularity = Column(String(8), nullable=False, default="day", server_default="day")
    source_used = Column(String(64), nullable=False)
    revision_kind = Column(String(16), nullable=False, default="overwrite",
                           server_default="overwrite")
    old_value = Column(String(255), nullable=True)
    new_value = Column(String(255), nullable=True)
    batch_id = Column(String(64), nullable=True)
    range_start = Column(String(64), nullable=True)
    range_end = Column(String(64), nullable=True)
    point_count = Column(Integer, nullable=True)
    reason = Column(String(128), nullable=True)
    revised_at = Column(DateTime, nullable=False, default=_now, server_default=func.now())

    def toDict(self) -> dict:
        return {
            "concept_id": self.concept_id, "entity_type": self.entity_type,
            "entity_id": self.entity_id, "date": self.date,
            "granularity": self.granularity, "source_used": self.source_used,
            "revision_kind": self.revision_kind,
            "old_value": self.old_value, "new_value": self.new_value,
            "batch_id": self.batch_id,
            "range_start": self.range_start, "range_end": self.range_end,
            "point_count": self.point_count, "reason": self.reason,
            "revised_at": self.revised_at.isoformat() if self.revised_at else None,
        }


class FetchLog(Base):
    __tablename__ = "fetch_log"

    id = Column(Integer, primary_key=True, autoincrement=True)
    source = Column(String(64), nullable=False, index=True)
    concept_id = Column(Integer, nullable=True, index=True)
    entity_type = Column(String(32), nullable=True)
    entity_id = Column(Integer, nullable=True)
    latency_ms = Column(Integer, nullable=True)
    status = Column(String(32), nullable=False)  # ok / 429 / timeout / 5xx / error
    detail = Column(String, nullable=True)
    # source-proxy-health: which proxy was used and how the outcome was classified.
    proxy_id = Column(Integer, nullable=True, index=True)
    classification = Column(String(16), nullable=True)  # ok / transient / ban / blocked
    real_source = Column(String(64), nullable=True, index=True)  # real data source (e.g., "eastmoney")
    # fix-silent-zero-yield-crawls: the endpoint actually called + the egress it
    # was called from. source/real_source alone cannot locate a failure — one
    # source spans reachable and unreachable hosts simultaneously (D5); the
    # cluster_id is what per-(cluster, function) demotion keys on (pods carry
    # SCRAW_CLUSTER_ID; read()-path rows leave it NULL).
    function_id = Column(Integer, ForeignKey("functions.id"), nullable=True, index=True)
    cluster_id = Column(Integer, nullable=True, index=True)
    timestamp = Column(DateTime, nullable=False, default=_now)

    def toDict(self) -> dict:
        return {
            "source": self.source, "concept_id": self.concept_id,
            "entity_type": self.entity_type, "entity_id": self.entity_id,
            "latency_ms": self.latency_ms, "status": self.status,
            "real_source": self.real_source,
            "detail": self.detail,
            "proxy_id": self.proxy_id, "classification": self.classification,
            "function_id": self.function_id, "cluster_id": self.cluster_id,
            "timestamp": self.timestamp.isoformat() if self.timestamp else None,
        }


class Schedule(Base):
    __tablename__ = "schedules"

    id = Column(Integer, primary_key=True, autoincrement=True)
    concept_id = Column(Integer, ForeignKey("concepts.id", ondelete="CASCADE"), nullable=False, index=True)
    cron_expr = Column(String(128), nullable=False)
    timezone = Column(String(64), nullable=False, default="UTC")
    enabled = Column(Boolean, nullable=False, default=True)
    last_run_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=_now)

    def toDict(self) -> dict:
        return {
            "id": self.id, "concept_id": self.concept_id, "cron_expr": self.cron_expr,
            "timezone": self.timezone, "enabled": self.enabled,
            "last_run_at": self.last_run_at.isoformat() if self.last_run_at else None,
        }


class Execution(Base):
    __tablename__ = "executions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    schedule_id = Column(Integer, ForeignKey("schedules.id", ondelete="CASCADE"), nullable=True, index=True)
    concept_id = Column(Integer, nullable=True, index=True)
    status = Column(String(32), nullable=False)  # success / failed / partial
    started_at = Column(DateTime, nullable=False, default=_now)
    finished_at = Column(DateTime, nullable=True)
    detail = Column(String, nullable=True)

    def toDict(self) -> dict:
        return {
            "id": self.id, "schedule_id": self.schedule_id, "concept_id": self.concept_id,
            "status": self.status,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            "detail": self.detail,
        }


# --- crawl-control-center (add-fund-crawl-control-center) ---------------------------
# A crawl policy is a *scope* statement: which concepts x which entities x which
# date policy x which frequency get crawled, on what cron, in which executor mode.
# The reconciler (refresh/reconciler.py) executes due policies; the legacy
# `schedules` table above stays dormant (concept-only, no executor binding).

class CrawlPolicy(Base):
    __tablename__ = "crawl_policies"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(128), unique=True, nullable=False, index=True)
    enabled = Column(Boolean, nullable=False, default=True)
    concept_ids = Column(JSONB, nullable=False)            # explicit concept id list
    entity_type = Column(String(32), nullable=False)
    entity_ids = Column(JSONB, nullable=True)              # NULL = all entities of the type
    date_policy = Column(JSONB, nullable=False)            # {mode: since_last|trailing|explicit, days?, start?, end?}
    frequency = Column(String(32), nullable=False, default="daily")   # plan hint: daily/weekly/monthly/quarterly
    mode = Column(String(16), nullable=False, default="per_date")     # series | per_date
    source_filter = Column(JSONB, nullable=True)           # NULL = all ranked sources
    force = Column(Boolean, nullable=False, default=False)  # override POLICY_MAX_FETCHES guardrail
    executor = Column(String(16), nullable=False, default="scrapy")  # scrapy | direct
    # Execution model (add-data-stream-engine task 4.1): auto|job|leasing.
    # auto (the default) and job both take the existing per-plan Job/scrapyd
    # path — so existing policies are byte-for-byte unchanged; leasing routes
    # the plan through the work-item split + lease queue (the scale path).
    launcher = Column(String(16), nullable=False, default="auto",
                      server_default="auto")  # auto | job | leasing
    script = Column(String(255), nullable=True)   # direct: module name to run (e.g. bulk_ingest_financials_aggregate)
    script_args = Column(JSONB, nullable=True)    # direct: CLI args for the script
    cron_expr = Column(String(128), nullable=False)
    timezone = Column(String(64), nullable=False, default="UTC")
    last_run_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=_now)

    runs = relationship("PolicyRun", back_populates="policy", cascade="all, delete-orphan")

    def toDict(self) -> dict:
        return {
            "id": self.id, "name": self.name, "enabled": self.enabled,
            "concept_ids": self.concept_ids, "entity_type": self.entity_type,
            "entity_ids": self.entity_ids, "date_policy": self.date_policy,
            "frequency": self.frequency, "mode": self.mode,
            "source_filter": self.source_filter, "force": self.force,
            "executor": self.executor, "launcher": self.launcher, "script": self.script,
            "script_args": self.script_args,
            "cron_expr": self.cron_expr, "timezone": self.timezone,
            "last_run_at": self.last_run_at.isoformat() if self.last_run_at else None,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class PolicyRun(Base):
    __tablename__ = "policy_runs"
    __table_args__ = (
        # 单飞必须是原子的：启动先 INSERT 一个 running 占位行，只有占位成功者继续
        # 规划。单靠先 SELECT 再 INSERT，两个同刻触发会都读到「无 open run」→ 双 Job。
        # 部分唯一索引把这一步变成 DB 级 CAS；NULL policy_id（adhoc）不受约束。
        Index("uq_policy_runs_one_open", "policy_id", unique=True,
              postgresql_where=text("status = 'running'"),
              sqlite_where=text("status = 'running'")),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    # panel-ops-console: nullable for ad-hoc (origin='adhoc') runs launched
    # without a persistent policy row; policy runs keep a non-null policy_id.
    policy_id = Column(Integer, ForeignKey("crawl_policies.id", ondelete="CASCADE"), nullable=True, index=True)
    origin = Column(String(16), nullable=False, default="policy")  # policy / adhoc
    # running | success | failed | refused | cancelled | stalled | skipped.
    # stalled (unblock-silent-dispatch-stalls): the executor never reported a terminal
    # state and the row passed its age ceiling — closed so single-flight stops blocking.
    # skipped: dispatch was skipped by single-flight; a record, never a run (never _OPEN,
    # never counted as an attempt or a yield).
    status = Column(String(32), nullable=False, default="running")
    plan_json = Column(JSONB, nullable=True)               # the compiled CrawlPlan
    job_ref = Column(String(255), nullable=True)           # "{cluster_name}/{job}" or scrapyd jobid
    cluster_id = Column(Integer, ForeignKey("clusters.id", ondelete="SET NULL"),
                         nullable=True, index=True)         # worker cluster that ran this (None=legacy/scrapyd)
    started_at = Column(DateTime, nullable=False, default=_now)
    finished_at = Column(DateTime, nullable=True)
    detail = Column(String, nullable=True)
    # fix-silent-zero-yield-crawls: run yield. plan_cells is recorded at launch
    # (the planner's emitted cell count); rows_attempted/rows_new are updated
    # INCREMENTALLY by the pod on each pipeline flush keyed by SCRAW_JOB_REF —
    # nullable so "absent" means "the pod never reported" (D1/D2/D3).
    plan_cells = Column(Integer, nullable=True)
    rows_attempted = Column(Integer, nullable=True)
    rows_new = Column(Integer, nullable=True)
    # bound-unfetchable-crawl-cells: cells the executor stopped issuing because
    # the (concept, entity) pair hit its per-run give-up budget. Written by the
    # pod at close (same SCRAW_JOB_REF channel as rows_*), nullable so "absent"
    # means "this run's executor did not report" — NOT "zero abandoned".
    # Without it a fully abandoned run (no fetch issued at all) is
    # indistinguishable from zero_yield ("fetched successfully, stored nothing"),
    # and the two have opposite remedies.
    rows_abandoned = Column(Integer, nullable=True)
    # restore-astock-daily-freshness: the item the executor is working on, written
    # INCREMENTALLY by the pod (same SCRAW_JOB_REF channel as rows_*). Format
    # "<item>|<done>/<planned>". NULL means "this run never reported progress" —
    # only then may a deadline close fall back to a reason-opaque detail instead
    # of naming where it died. The reconciler clears it on close so a re-run does
    # not inherit the previous run's stale position (alembic 0026).
    progress = Column(String(255), nullable=True)
    cancelled_by = Column(String(128), nullable=True)  # actor identity when status='cancelled'

    policy = relationship("CrawlPolicy", back_populates="runs")
    cluster = relationship("Cluster")

    def toDict(self) -> dict:
        return {
            "id": self.id, "policy_id": self.policy_id, "origin": self.origin,
            "status": self.status,
            "plan_json": self.plan_json, "job_ref": self.job_ref,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            "detail": self.detail,
            "cluster_id": self.cluster_id,
            "plan_cells": self.plan_cells,
            "rows_attempted": self.rows_attempted,
            "rows_new": self.rows_new,
            "progress": self.progress,
            "cancelled_by": self.cancelled_by,
        }


class DataCensus(Base):
    """Latest per-store observation census (add-shard-aware-coverage).

    One row per observation store: the local master table plus each shard
    foreign server. Written ONLY by an explicit census refresh (panel action
    or CLI); pages read these rows and never collect. Shard figures come
    from catalog/stats probes over dblink (approximate_row_count + chunk
    catalog) — never fact-table scans (runbook OOM landmine).
    """
    __tablename__ = "data_census"

    id = Column(Integer, primary_key=True, autoincrement=True)
    store = Column(String(64), unique=True, nullable=False, index=True)
    kind = Column(String(16), nullable=False)          # local | shard
    # 64-bit counters (widen-census-bigint): the local store crossed the int4
    # byte ceiling on 2026-11-08 (2.87 GB) and every refresh since 2026-11-03
    # died with "integer out of range" — swallowed as a warning, so sampled_at
    # silently froze at the last good read.
    approx_rows = Column(BigInteger, nullable=True)    # exact for local, ≈ for shards
    exact = Column(Boolean, nullable=False, default=False)
    total_size_bytes = Column(BigInteger, nullable=True)
    chunks = Column(Integer, nullable=True)            # Timescale chunks (shards)
    time_range_end = Column(String(64), nullable=True) # chunk-catalog max(range_end)
    error = Column(String, nullable=True)              # probe failure (e.g. no dblink)
    # obs_month bucket distribution for the LOCAL store (add-data-stream-engine
    # task 2.7): {"YYYY-MM": rows, ..., "_unmappable": n} — computed once per
    # census refresh (one GROUP BY scan), cached here so the watermark page
    # never re-scans. The _unmappable count is the future default-partition
    # territory (sentinels/garbage that obs_month_of maps to NULL).
    obs_month_dist = Column(JSONB, nullable=True)
    sampled_at = Column(DateTime, nullable=False, default=_now)

    def toDict(self) -> dict:
        return {
            "store": self.store, "kind": self.kind,
            "approx_rows": self.approx_rows, "exact": self.exact,
            "total_size_bytes": self.total_size_bytes, "chunks": self.chunks,
            "time_range_end": self.time_range_end, "error": self.error,
            "sampled_at": self.sampled_at.isoformat() if self.sampled_at else None,
        }


class ConceptCoverage(Base):
    """Per-concept coverage cache (panel-data-coverage-cache).

    One row per concept with observations; ``/panel/data`` and the
    ``data_stats`` unfiltered detail read these rows instead of aggregating
    6M+ ``semantic_observations`` live (~102 s as previously formulated).
    ``rows`` counts covered observation POINTS (five-column tuple, coexisting
    sources deduped to one), matching ``coverage_by_concept``. Maintained
    INCREMENTALLY by the write hook (visibility.coverage.bump_rollups,
    add-data-stream-engine task 2.3) as the projection of
    concept_source_stats; the hourly full-table refresh is retired. The
    exact rebuild (fd-open-data-mcp rebuild-rollups / panel refresh action)
    recomputes from row level and is the ground truth.
    """
    __tablename__ = "concept_coverage"

    concept_id = Column(Integer, ForeignKey("concepts.id", ondelete="CASCADE"),
                        primary_key=True)
    rows = Column(Integer, nullable=False)           # covered observation points
    latest_date = Column(String(64), nullable=True)  # canonical YYYY-MM-DD
    last_fetch = Column(DateTime, nullable=True)
    sources = Column(Integer, nullable=False, default=0)
    # Cross-source duplicate-point counter (add-data-stream-engine task 2.3):
    # points covered by MORE THAN ONE source, so points = sum(stats.rows) -
    # coexisting_points keeps the "coexisting sources count as ONE point"
    # caliber under INCREMENTAL maintenance (census 2026-11-04: zero
    # coexistence today, but the counter keeps the semantics exact if it
    # appears). Maintained by the write hook alongside the stats table.
    coexisting_points = Column(Integer, nullable=False, default=0)
    computed_at = Column(DateTime, nullable=False, default=_now)


class CoverageWave(Base):
    """Crawl-coverage expansion wave bookkeeping (expand-crawl-coverage).

    One row per planned backfill wave: a (entity_type, frequency,
    coverage_state) slice of the gap set, materialized as one or more
    DISABLED backfill ``crawl_policies`` (``policy_ids``) launched through
    ``launch_policy`` (the policy_trigger_now path). Wave policies are
    created with ``enabled=False`` so the reconciler's cron path never fires
    them — expansion launches are always one-shot and explicit.

    Status flow: planned -> running -> verifying -> done | paused. ``paused``
    blocks all further wave launches until an operator resumes (spec
    crawl-coverage-expansion: wave gating on verified yield).
    """
    __tablename__ = "coverage_waves"

    id = Column(Integer, primary_key=True, autoincrement=True)
    entity_type = Column(String(32), nullable=False, index=True)
    frequency_bucket = Column(String(32), nullable=False)   # concept.frequency value
    coverage_state = Column(String(16), nullable=False)     # never | stale
    concept_ids = Column(JSONB, nullable=False)             # wave scope (may shrink on re-plan)
    date_policy = Column(JSONB, nullable=False)
    mode = Column(String(16), nullable=False, default="per_date")
    status = Column(String(16), nullable=False, default="planned", index=True)
    policy_ids = Column(JSONB, nullable=True)               # crawl_policies created for this wave
    rows_new = Column(Integer, nullable=True)               # aggregated at verification
    concepts_before = Column(Integer, nullable=True)        # covered count at wave creation
    concepts_after = Column(Integer, nullable=True)         # covered count at closure
    detail = Column(String, nullable=True)                 # pause reason / gate evidence
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)

    def toDict(self) -> dict:
        return {
            "id": self.id, "entity_type": self.entity_type,
            "frequency_bucket": self.frequency_bucket,
            "coverage_state": self.coverage_state,
            "concept_ids": self.concept_ids, "date_policy": self.date_policy,
            "mode": self.mode, "status": self.status,
            "policy_ids": self.policy_ids, "rows_new": self.rows_new,
            "concepts_before": self.concepts_before, "concepts_after": self.concepts_after,
            "detail": self.detail,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


# --- multi-cluster registry (add-multi-cluster-master-db) --------------------
# The master control plane dispatches crawl plans to a dynamic fleet of worker
# clusters (cloud servers). Adding a server = insert a row + mount its kubeconfig
# as a Secret on the reconciler pod; no code change. ClusterScheduler picks a
# cluster per plan (tags cover the plan's real_sources, egress not circuit-open,
# least open runs, under capacity).

class Cluster(Base):
    """A worker cluster in the multi-cluster fleet. The reconciler launches crawl
    Jobs here via its k8s API (api_server + token/ca from the kubeconfig Secret
    named by ``kubeconfig_secret``, mounted at /kubeconfigs/<name>/). Workers are
    stateless: read a plan ConfigMap, fetch, upsert into the shared master PG."""
    __tablename__ = "clusters"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(64), unique=True, nullable=False, index=True)
    api_server = Column(String(255), nullable=False)        # https://<host>:6443
    namespace = Column(String(64), nullable=False, default="scraw")
    # Worker image for Jobs launched on this cluster. The default is env-driven
    # (SCRAW_K8S_IMAGE) with a NEUTRAL public fallback — the OSS core must not
    # hardcode an internal registry host (add-data-stream-engine task 6.1);
    # deployments point it at their registry via the env var.
    image = Column(String(255), nullable=False,
                   default=lambda: os.environ.get(
                       "SCRAW_K8S_IMAGE", "scraw-fd-open-data-mcp:latest"))
    tags = Column(JSONB, nullable=True)                     # real_sources this cluster can fetch, e.g. ["eastmoney","sina"]
    capacity = Column(Integer, nullable=False, default=4)   # max concurrent open runs
    kubeconfig_secret = Column(String(128), nullable=True)  # k8s Secret name holding this cluster's kubeconfig
    enabled = Column(Boolean, nullable=False, default=True)
    # Runtime hints for Jobs launched on this cluster (china-cheap onboarding):
    # {"database_url": ..., "redis_url": ..., "dns_nameservers": [...]} — pods on
    # nodes whose ONLY reachable path to the canonical DB is a relay (e.g. the
    # aliyun NodePort forwarders) or whose pod-overlay DNS is unreachable.
    runtime_hints = Column(JSONB, nullable=True)
    created_at = Column(DateTime, nullable=False, default=_now)

    def toDict(self) -> dict:
        return {
            "id": self.id, "name": self.name, "api_server": self.api_server,
            "namespace": self.namespace, "image": self.image, "tags": self.tags,
            "capacity": self.capacity, "kubeconfig_secret": self.kubeconfig_secret,
            "enabled": self.enabled,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


# --- source-proxy-health (add-source-proxy-health) -------------------------------------
# Reliability binds to (source, proxy_id), not source alone: a ban is an IP-level
# event, so the same source may be fine through proxy B while proxy A is blocked.

class Proxy(Base):
    """An upstream proxy IP in the pool. `scheme='direct'` means no upstream proxy
    (the cluster's own egress), ranked first so proxies are only used when direct is
    banned. Permanently-banned proxies are retired; replacements start clean."""
    __tablename__ = "proxies"

    id = Column(Integer, primary_key=True, autoincrement=True)
    scheme = Column(String(16), nullable=False)  # direct / http / https / socks5
    ip = Column(String(64), nullable=False)      # "direct" for scheme=direct, else the IP
    port = Column(Integer, nullable=True)
    auth = Column(String(255), nullable=True)    # "user:pass" or None
    status = Column(String(16), nullable=False, default="active")  # active / retired
    label = Column(String(64), nullable=True)
    cluster_id = Column(Integer, ForeignKey("clusters.id", ondelete="SET NULL"),
                         nullable=True, index=True)         # per-cluster direct egress (None = shared/legacy)
    # panel-ops-console: mirror the provider columns fd-proxy-service migration
    # 001 added to the same physical table (the crawler never writes them; the
    # panel proxy page groups rows by owner). Types must match that migration:
    # it declares `provider TEXT`, so a bounded String here would make a freshly
    # built database diverge from the live one.
    provider = Column(Text, nullable=True)         # owning provider (gost-own, paid-static, …)
    provider_meta = Column(JSONB, nullable=True)
    # fd-proxy-service migration 002_mihomo_routing_concurrency.sql: per-address
    # global in-flight cap; NULL = the provider default (itself NULL = uncapped).
    max_concurrency = Column(Integer, nullable=True)
    created_at = Column(DateTime, nullable=False, default=_now)
    retired_at = Column(DateTime, nullable=True)

    def toDict(self) -> dict:
        return {
            "id": self.id, "scheme": self.scheme, "ip": self.ip, "port": self.port,
            "status": self.status, "label": self.label, "cluster_id": self.cluster_id,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "retired_at": self.retired_at.isoformat() if self.retired_at else None,
        }


class SourceProxyHealth(Base):
    """Cold aggregate of per-(source, proxy_id) circuit health. Hot state (state,
    fail_streak, cooldown_until) is mirrored in Redis by the circuit updater; this
    table is the auditable record + the source of `accessibility` derivation."""
    __tablename__ = "source_proxy_health"
    __table_args__ = (
        UniqueConstraint("source", "proxy_id", name="uq_source_proxy"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    source = Column(String(64), nullable=False, index=True)
    proxy_id = Column(Integer, ForeignKey("proxies.id", ondelete="CASCADE"), nullable=False, index=True)
    state = Column(String(16), nullable=False, default="closed")  # closed / open / half_open
    fail_streak = Column(Integer, nullable=False, default=0)
    success_streak = Column(Integer, nullable=False, default=0)
    last_fetch_at = Column(DateTime, nullable=True)
    last_success_at = Column(DateTime, nullable=True)
    banned_at = Column(DateTime, nullable=True)
    cooldown_until = Column(DateTime, nullable=True)
    open_cycles = Column(Integer, nullable=False, default=0)  # K-counter for permanent retirement
    permanent = Column(Boolean, nullable=False, default=False)
    updated_at = Column(DateTime, default=_now, onupdate=_now)

    def toDict(self) -> dict:
        return {
            "source": self.source, "proxy_id": self.proxy_id, "state": self.state,
            "fail_streak": self.fail_streak, "success_streak": self.success_streak,
            "last_success_at": self.last_success_at.isoformat() if self.last_success_at else None,
            "banned_at": self.banned_at.isoformat() if self.banned_at else None,
            "cooldown_until": self.cooldown_until.isoformat() if self.cooldown_until else None,
            "open_cycles": self.open_cycles, "permanent": self.permanent,
        }


class BanRule(Base):
    """Per-source ban-classification rule. Matched in priority order (desc); first
    match wins. rule_type: status (http status code/pattern), error (exception
    message substring), body (response body regex). classification: ok / transient
    / ban / blocked / permanent. `streak_min` gates the rule (e.g.
    RemoteDisconnected -> ban only after streak >= 3). `permanent` marks a failure
    intrinsic to the request (the endpoint does not exist), not a route-health
    signal - it must not move a proxy circuit."""
    __tablename__ = "ban_rules"

    id = Column(Integer, primary_key=True, autoincrement=True)
    source = Column(String(64), nullable=False, index=True)
    rule_type = Column(String(16), nullable=False)  # status / error / body
    pattern = Column(String(255), nullable=False)
    classification = Column(String(16), nullable=False)  # ok / transient / ban / blocked / permanent
    streak_min = Column(Integer, nullable=False, default=0)
    priority = Column(Integer, nullable=False, default=0)
    enabled = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, nullable=False, default=_now)

    def toDict(self) -> dict:
        return {
            "id": self.id, "source": self.source, "rule_type": self.rule_type,
            "pattern": self.pattern, "classification": self.classification,
            "streak_min": self.streak_min, "priority": self.priority, "enabled": self.enabled,
        }


class SourceRateLimit(Base):
    """Per-source politeness rate limit (token bucket). Distinct from refresh
    frequency scheduling (scheduled-refresh). Enforced at fetch time against
    Redis `rate:{source}:{proxy_id}`."""
    __tablename__ = "source_rate_limits"
    __table_args__ = (
        UniqueConstraint("source", name="uq_source_rate_limit"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    source = Column(String(64), nullable=False, index=True)
    max_qps = Column(Float, nullable=False, default=1.0)
    max_concurrent = Column(Integer, nullable=False, default=4)
    updated_at = Column(DateTime, default=_now, onupdate=_now)

    def toDict(self) -> dict:
        return {
            "source": self.source, "max_qps": self.max_qps,
            "max_concurrent": self.max_concurrent,
        }


class SourceProbe(Base):
    """Per-source probe command used by the probe job to test whether a banned
    ``(source, proxy_id)`` has recovered. Data-driven (not code) so onboarding a
    new source is a row insert, not a code change. ``params`` is a JSON dict of
    the upstream call's kwargs (a cheap, known-good fetch - the result is not
    used, only whether the call is classified as a ban)."""
    __tablename__ = "source_probes"
    __table_args__ = (
        UniqueConstraint("source", name="uq_source_probe"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    source = Column(String(64), nullable=False, index=True)
    command = Column(String(128), nullable=False)
    params = Column(JSON, nullable=False, default=dict)
    enabled = Column(Boolean, nullable=False, default=True)
    updated_at = Column(DateTime, default=_now, onupdate=_now)

    def toDict(self) -> dict:
        return {
            "source": self.source, "command": self.command,
            "params": self.params, "enabled": self.enabled,
        }


# --- Retrofitted from the live database -----------------------------------------
# These two tables exist in the canonical database and are read/written with raw
# SQL, but no model described them — they were created by ad-hoc scripts under
# scripts/. Declared here so the schema can be built from code alone. Column
# definitions, unique constraints and index names match the live tables so a
# freshly built database can be compared against the canonical one.

class EntityEmbedding(Base):
    """Vector embedding of an entity, keyed ``(entity_id, model)``.

    Created by ``scripts/generate_entity_embeddings.py``; read by
    ``embeddings/generator.py`` and ``semantic/entity_search.py``. ``embedding``
    holds a serialised vector as TEXT (not JSONB — the two embedding tables
    differ on this).
    """
    __tablename__ = "entity_embeddings"
    __table_args__ = (
        UniqueConstraint("entity_id", "model", name="entity_embeddings_entity_id_model_key"),
        Index("idx_entity_embeddings_entity_id", "entity_id"),
        Index("idx_entity_embeddings_model", "model"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    entity_id = Column(Integer, nullable=False)
    embedding = Column(Text, nullable=False)
    model = Column(String(128), nullable=False)
    created_at = Column(DateTime, default=_now)

    def toDict(self) -> dict:
        return {
            "id": self.id, "entity_id": self.entity_id,
            "model": self.model, "created_at": self.created_at,
        }


class ConceptEmbedding(Base):
    """Vector embedding of a concept, keyed ``(concept_id, model)``.

    Created by ``scripts/migrate_add_vector_search.py``; read by ``ai_search.py``
    and ``semantic_search.py``. ``embedding`` is JSONB (``entity_embeddings``
    stores TEXT instead).
    """
    __tablename__ = "concept_embeddings"
    __table_args__ = (
        UniqueConstraint("concept_id", "model", name="concept_embeddings_concept_id_model_key"),
        Index("idx_concept_embeddings_concept_id", "concept_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    concept_id = Column(Integer, nullable=False)
    embedding = Column(JSONB, nullable=False)
    model = Column(String(128), nullable=False)
    created_at = Column(DateTime, default=_now)

    def toDict(self) -> dict:
        return {
            "id": self.id, "concept_id": self.concept_id,
            "model": self.model, "created_at": self.created_at,
        }


# --- crawl platform control tables (crawl-platform) ---------------------------
# Central control-plane tables shared with the spider platform dispatcher
# (same database/schema as crawl_policies). The dispatcher mirrors every
# spiders/*/manifest.yaml into crawl_sources; operators/agents trigger work by
# inserting pending_runs and ask for teardown via crawl_runs.cancel_requested.
# Column names match the deployed DDL (change crawl-platform task 2.3) exactly;
# the tables already exist in the canonical PG, the models exist so tests
# (Base.metadata.create_all on sqlite) and the panel/MCP read+write paths share
# one schema definition. Timestamps are TIMESTAMPTZ in PG; readers treat naive
# values as UTC (the same writer contract snapshot._as_aware_utc documents).

PLATFORM_PENDING_STATUSES = ("pending", "claimed", "done", "failed", "cancelled")
# crawl_runs.status values (runners write these; cancel_requested is a flag)
PLATFORM_RUN_STATUSES = ("running", "success", "failed", "cancelled", "skipped")


class ConceptSourceStats(Base):
    """Per-(concept, source) observation rollup (add-data-stream-engine 2.3).

    The write-path rollup: one row per (concept_id, source_used) with the
    row count, latest observation date and most recent fetch for that pair.
    ``concept_coverage`` is its materialized per-concept projection — the
    write hook (visibility.coverage.bump_rollups) updates this table inside
    the same transaction as the observation insert, then recomputes the
    touched concept's coverage row FROM this table (a handful of rows), so
    coverage reads never touch ``semantic_observations`` and the hourly
    full-table refresh retires (census 2026-11-04: the refresh measured
    ~102 s at 6.3M rows and scales linearly with the table).

    ``rows`` per source equals the source's covered points by construction:
    uq_sem_obs makes (point, source) unique.
    """

    __tablename__ = "concept_source_stats"
    __table_args__ = (
        UniqueConstraint("concept_id", "source_used", name="uq_concept_source"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    concept_id = Column(Integer, ForeignKey("concepts.id", ondelete="CASCADE"),
                        nullable=False, index=True)
    source_used = Column(String(64), nullable=False)
    rows = Column(Integer, nullable=False, default=0)
    latest_date = Column(String(64), nullable=True)
    last_fetch = Column(DateTime, nullable=True)

    def toDict(self) -> dict:
        return {
            "concept_id": self.concept_id, "source_used": self.source_used,
            "rows": self.rows, "latest_date": self.latest_date,
            "last_fetch": self.last_fetch.isoformat() if self.last_fetch else None,
        }


class CrawlSite(Base):
    """A member site of the crawl platform federation (tencent, nbs-workers,
    law, ...). Sources reference a site; triggers fail loudly when the site is
    not registered here (FK)."""
    __tablename__ = "crawl_sites"

    # Column shapes mirror the deployed central DDL exactly (adopted into the
    # chain by 0006_control_plane_adoption; reports/adoption-diff.md is the
    # per-column reconciliation record).
    id = Column(Text, primary_key=True)               # e.g. "tencent"
    description = Column(Text, nullable=False, server_default="")
    kind = Column(Text, nullable=False, server_default="docker")
    enabled = Column(Boolean, nullable=False, server_default=true())
    last_seen_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False,
                        default=_now, server_default=func.now())

    def toDict(self) -> dict:
        return {
            "id": self.id, "description": self.description, "kind": self.kind,
            "enabled": self.enabled,
            "last_seen_at": self.last_seen_at.isoformat() if self.last_seen_at else None,
        }


class CrawlSource(Base):
    """One spider of the platform, mirrored from the content repo's
    spiders/*/manifest.yaml by the dispatcher (``kind``='platform'), or a
    federated member registered by seed (``kind``='federated': the law line's
    CronJobs — scheduling stays in its own chart, the control plane only
    reads the runner declaration and queues pending_runs). ``schedule`` NULL
    means the source is registered but not lit up (未点亮) — no automatic
    runs; federated members are always platform-unlit by definition."""
    __tablename__ = "crawl_sources"

    source = Column(Text, primary_key=True)
    # No index on site: the deployed table carries none (adoption-diff #5) —
    # crawl_sources is a few dozen rows, a seq scan beats an index.
    site = Column(Text, ForeignKey("crawl_sites.id"), nullable=True)
    schedule = Column(Text, nullable=True)            # NULL = 未点亮
    # Per-source timezone the ``schedule`` cron is matched in (0009). NULL =
    # UTC, the historical default the whole fleet is calibrated to; a source
    # whose window only works at a local hour (login-gated crawls needing a
    # human at the keyboard) sets e.g. 'Asia/Shanghai'. An unknown/invalid tz
    # degrades to UTC (never raises).
    schedule_tz = Column(Text, nullable=True)
    enabled = Column(Boolean, nullable=False, default=True, server_default=true())
    last_commit = Column(Text, nullable=True)
    # session-pool: the source's login profile (spiders/<source>/login.py
    # declares it); NULL = anonymous crawl, no identity pool consulted.
    auth_profile = Column(Text, nullable=True)
    # legal-line-federation: execution-body registration. 'platform' rows are
    # dispatcher-mirrored manifest sources; 'federated' rows carry a runner
    # declaration (image + command + timeout) the dispatcher executes verbatim
    # when a pending_runs row is claimed. frozen_reason set = 注册冻结: the
    # trigger refuses with the reason (a retired member stays visible).
    kind = Column(Text, nullable=False, default="platform",
                  server_default="platform")          # 'platform' | 'federated'
    runner_image = Column(Text, nullable=True)        # full image ref incl. tag
    runner_command = Column(JSONB, nullable=True)     # argv list, e.g. ["node","bin/x.mjs"]
    timeout_seconds = Column(Integer, nullable=True)  # declared job deadline
    # legal-line-federation (0008): Secret names the dispatcher envFrom's into
    # this source's Job — mechanical injection (RustFS credentials etc.), not
    # source business logic. NULL = nothing injected.
    runner_env_from = Column(JSONB, nullable=True)
    frozen_reason = Column(Text, nullable=True)       # set = frozen (不可触发)
    updated_at = Column(DateTime(timezone=True), nullable=False,
                        default=_now, server_default=func.now())

    @property
    def runner_declared(self) -> bool:
        """A complete runner declaration (both image and argv) is present —
        the minimum for the dispatcher to execute a federated row."""
        return bool(self.runner_image and self.runner_command)

    def toDict(self) -> dict:
        return {
            "source": self.source, "site": self.site, "schedule": self.schedule,
            "schedule_tz": self.schedule_tz,
            "enabled": self.enabled, "last_commit": self.last_commit,
            "auth_profile": self.auth_profile,
            "kind": self.kind, "runner_image": self.runner_image,
            "runner_command": self.runner_command,
            "timeout_seconds": self.timeout_seconds,
            "runner_env_from": self.runner_env_from,
            "frozen_reason": self.frozen_reason,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class CrawlRun(Base):
    """A platform run reported to crawl_runs (all sites). ``cancel_requested``
    is the cooperative-cancel checkpoint flag: control planes only SET it; the
    runner observes it and closes its own row as cancelled."""
    __tablename__ = "crawl_runs"

    id = Column(Bigint, primary_key=True, autoincrement=True)
    source = Column(Text, nullable=False)
    kind = Column(Text, nullable=False, default="runtime", server_default="runtime")
    status = Column(Text, nullable=False)  # running|success|failed|cancelled|skipped
    started_at = Column(DateTime(timezone=True), nullable=False)
    finished_at = Column(DateTime(timezone=True), nullable=True)
    # Prod column is NOT NULL DEFAULT 0 (unknown yield records 0, the same
    # convention federation rows use); the model must match or sqlite fixtures
    # silently allow NULLs that production rejects (2026-09-27 incident).
    rows_written = Column(Integer, nullable=False, server_default="0")
    error_head = Column(Text, nullable=True)
    commit_sha = Column(Text, nullable=True)
    image_tag = Column(Text, nullable=True)
    cancel_requested = Column(DateTime(timezone=True), nullable=True)
    pending_run_id = Column(Bigint, nullable=True)    # trigger lineage, no hard FK
    # session-pool: the crawl_identities.account_alias whose leased session the
    # run was injected with (NULL = anonymous run). Alias, not FK — the pool
    # table is keyed (source, account_alias) and rows outlive runs.
    identity_alias = Column(Text, nullable=True)
    # legal-line-federation (telemetry contract): quality metrics the runner
    # self-reports at close (loader: effective_body_ratio / coverage_count).
    # NULL = not reported (mirror-only rows, legacy runners).
    metrics = Column(JSONB, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False,
                        default=_now, server_default=func.now())

    # Deployed index (adoption-diff #6): source-scoped run history, newest
    # first — DESC participates in alembic's index comparison, so it is
    # declared, not just documented. No standalone status/source indexes:
    # production has none. Sits after the columns: it references created_at.
    __table_args__ = (
        Index("crawl_runs_source_idx", "source", created_at.desc()),
    )

    def toDict(self) -> dict:
        return {
            "id": self.id, "source": self.source, "kind": self.kind,
            "status": self.status,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            "rows_written": self.rows_written, "error_head": self.error_head,
            "commit_sha": self.commit_sha, "image_tag": self.image_tag,
            "cancel_requested": (self.cancel_requested.isoformat()
                                 if self.cancel_requested else None),
            "pending_run_id": self.pending_run_id,
            "identity_alias": self.identity_alias,
            "metrics": self.metrics,
        }


class CrawlItem(Base):
    """Per-run payload rows (crawl_items): item batch jsonb keyed (run, idx)."""
    __tablename__ = "crawl_items"
    __table_args__ = (
        PrimaryKeyConstraint("run_id", "idx", name="crawl_items_pkey"),
    )

    run_id = Column(Bigint, ForeignKey("crawl_runs.id", ondelete="CASCADE"),
                    nullable=False)
    idx = Column(Integer, nullable=False)
    payload = Column(JSONB, nullable=False)

    def toDict(self) -> dict:
        return {"run_id": self.run_id, "idx": self.idx, "payload": self.payload}


class CrawlResultRow(Base):
    """Delivered rows of a CrawlTask (crawl_result_rows), keyed (task_id, seq).

    The durable, callable home of self-serve crawl output: the control plane
    writes rows here at delivery (alongside the custody adapter), and the
    owner-scoped `crawl_result` read tool serves them back. Owner isolation is
    enforced by joining crawl_tasks (owner_kind/owner_id); this table itself
    carries no cross-owner query path. Canonical observations never live here.
    """
    __tablename__ = "crawl_result_rows"
    __table_args__ = (
        PrimaryKeyConstraint("task_id", "seq", name="crawl_result_rows_pkey"),
    )
    task_id = Column(Bigint, ForeignKey("crawl_tasks.id", ondelete="CASCADE"),
                     nullable=False)
    seq = Column(Integer, nullable=False)
    data = Column(JSONB, nullable=False)

    def toDict(self) -> dict:
        return {"seq": self.seq, "data": self.data}


class DataFlow(Base):
    """A user-maintained, long-lived monitored data flow (data-flow-steward).

    Binds what to watch (target), how the source is resolved (existing catalog
    vs a crawl task), refresh cadence, delivery targets, and an optional
    dashboard ref. The pack's agent creates/edits this record; the platform's
    scheduler runs each round (refresh -> evaluate -> notify -> dashboard).
    Owner-scoped like crawl_tasks; cross-owner reads are refused.
    """
    __tablename__ = "data_flows"
    __table_args__ = (
        Index("ix_data_flows_owner", "owner_kind", "owner_id", "created_at"),
    )

    id = Column(Bigint, primary_key=True, autoincrement=True)
    owner_kind = Column(String(16), nullable=False)   # wire | yizuo | internal
    owner_id = Column(Text, nullable=False)
    label = Column(Text)
    # what to watch: {"kind": "concept"/"series", "ref": "..."} freeform target
    target = Column(JSONB, nullable=False)
    # how the source resolves: 'existing' (catalog) | 'crawl' (crawl_tasks)
    source_kind = Column(String(16), nullable=False, default="existing")
    source_ref = Column(Text)                          # source/concept id, or crawl_task id
    cadence = Column(Text)                             # cron expr or 'daily'/'weekly'
    delivery_targets = Column(JSONB, nullable=False, default=list)  # [{channel, ...}]
    dashboard_ref = Column(Text)                       # wire artifact/dashboard id (optional)
    status = Column(String(16), nullable=False, default="active",
                    server_default="active")           # active | paused
    last_run_at = Column(DateTime(timezone=True))       # advances only on success
    last_attempt_at = Column(DateTime(timezone=True))    # every attempt
    consecutive_failures = Column(Integer, default=0, server_default="0")
    missed = Column(Integer, default=0, server_default="0")
    last_missed_at = Column(DateTime(timezone=True))
    last_outcome = Column(Text)
    last_error = Column(Text)
    created_at = Column(DateTime(timezone=True), nullable=False, default=_now,
                        server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, default=_now,
                        server_default=func.now())

    def toDict(self) -> dict:
        return {
            "id": self.id, "owner_kind": self.owner_kind,
            "owner_id": self.owner_id, "label": self.label,
            "target": self.target, "source_kind": self.source_kind,
            "source_ref": self.source_ref, "cadence": self.cadence,
            "delivery_targets": self.delivery_targets or [],
            "dashboard_ref": self.dashboard_ref, "status": self.status,
            "last_run_at": self.last_run_at.isoformat() if self.last_run_at else None,
            "last_attempt_at": self.last_attempt_at.isoformat() if self.last_attempt_at else None,
            "consecutive_failures": self.consecutive_failures,
            "missed": self.missed,
            "last_missed_at": self.last_missed_at.isoformat() if self.last_missed_at else None,
            "last_outcome": self.last_outcome, "last_error": self.last_error,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class DataFlowDelivery(Base):
    """One delivery attempt for a data flow (data-flow-steward 4.3 audit).

    A row per channel attempt: which flow, channel kind, target, outcome,
    error, and a short message digest. Owner is denormalized so the
    owner-scoped query needs no join; cascade keeps it bounded by the flow.
    """
    __tablename__ = "data_flow_deliveries"
    __table_args__ = (
        Index("ix_data_flow_deliveries_flow", "flow_id", "created_at"),
        Index("ix_data_flow_deliveries_owner", "owner_kind", "owner_id", "created_at"),
    )

    id = Column(Bigint, primary_key=True, autoincrement=True)
    flow_id = Column(Bigint, ForeignKey("data_flows.id", ondelete="CASCADE"),
                     nullable=False)
    owner_kind = Column(String(16), nullable=False)
    owner_id = Column(Text, nullable=False)
    initiator = Column(String(255))                    # actor that ran the round
    channel = Column(String(16), nullable=False)       # im | webhook | email
    target = Column(Text)                              # url / chat/binding / email to
    status = Column(String(16), nullable=False)        # sent | failed | skipped
    error = Column(Text)                               # skip/failure reason
    message_digest = Column(String(64))                # sha256(message)[:16]
    created_at = Column(DateTime(timezone=True), nullable=False, default=_now,
                        server_default=func.now())

    def toDict(self) -> dict:
        return {
            "id": self.id, "flow_id": self.flow_id,
            "owner_kind": self.owner_kind, "owner_id": self.owner_id,
            "initiator": self.initiator,
            "channel": self.channel, "target": self.target,
            "status": self.status, "error": self.error,
            "message_digest": self.message_digest,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class PendingRun(Base):
    """A requested-but-not-yet-executed platform run. Control planes (panel /
    MCP tools) INSERT; the site dispatcher atomically claims (status pending ->
    claimed + lease), executes, and writes back the terminal status."""
    __tablename__ = "pending_runs"
    __table_args__ = (
        CheckConstraint(
            "status in ('pending','claimed','done','failed','cancelled')",
            name="pending_runs_status_check"),
        Index("pending_runs_site_idx", "site", "status", "created_at"),
    )

    id = Column(Bigint, primary_key=True, autoincrement=True)
    source = Column(Text, nullable=False)
    site = Column(Text, ForeignKey("crawl_sites.id"), nullable=False,
                  server_default="tencent")
    params = Column(JSONB, nullable=False, default=dict)  # param overrides; prod DEFAULT '{}' (sqlite can't compile the ::jsonb server default)
    requested_by = Column(Text, nullable=False, default="console",
                          server_default="console")
    status = Column(Text, nullable=False, default="pending",
                    server_default="pending")
    claimed_by = Column(Text, nullable=True)
    claimed_at = Column(DateTime(timezone=True), nullable=True)
    lease_until = Column(DateTime(timezone=True), nullable=True)
    attempts = Column(Integer, nullable=False, default=0, server_default="0")
    max_attempts = Column(Integer, nullable=False, default=2, server_default="2")
    run_id = Column(Bigint, nullable=True)            # -> crawl_runs.id once started
    error_head = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False,
                        default=_now, server_default=func.now())
    finished_at = Column(DateTime(timezone=True), nullable=True)

    def toDict(self) -> dict:
        return {
            "id": self.id, "source": self.source, "site": self.site,
            "params": self.params, "requested_by": self.requested_by,
            "status": self.status, "claimed_by": self.claimed_by,
            "claimed_at": self.claimed_at.isoformat() if self.claimed_at else None,
            "lease_until": self.lease_until.isoformat() if self.lease_until else None,
            "attempts": self.attempts, "max_attempts": self.max_attempts,
            "run_id": self.run_id, "error_head": self.error_head,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
        }


# --- authenticated-crawling identity pool (session-pool) -----------------------
# Mirror of the central identity-pool tables (created by change session-pool
# task 1.1 in the central fd_open_data database). Column names match the
# deployed DDL exactly; the panel reads these read-only (logins happen on the
# login site) while the auth_request_login MCP tool only registers rows in
# login_required + note events. Timestamps are TIMESTAMPTZ in PG; sqlite tests
# read them back naive (the writer contract snapshot._as_aware_utc documents).
IDENTITY_STATUSES = ("login_required", "active", "cooldown", "banned", "retired")
IDENTITY_EVENT_KINDS = (
    "login", "probe", "small_batch", "lease_acquired", "lease_released",
    "lease_expired", "auth_failed", "suspect_yield", "banned", "note",
)


class CrawlIdentity(Base):
    """One account identity in a source's pool (crawl_identities).

    Five-state machine: login_required -> active -> (cooldown | banned |
    retired); UNIQUE(source, account_alias). The lease_* columns implement the
    table-semantics atomic lease (claim writes owner + token + TTL; TTL expiry
    is lazily re-claimable). Sessions live in object storage (session_ref);
    credentials in k8s secrets (credentials_secret_ref) — neither here."""
    __tablename__ = "crawl_identities"
    __table_args__ = (
        # Constraint/index names are the deployed ones (adoption-diff #9) so
        # the adopted revision, production and these models stay byte-equal.
        UniqueConstraint("source", "account_alias",
                         name="crawl_identities_source_account_alias_key"),
        CheckConstraint(
            "status in ('login_required','active','cooldown','banned','retired')",
            name="crawl_identities_status_check"),
        CheckConstraint("automation in ('auto','assisted')",
                        name="crawl_identities_automation_check"),
        Index("crawl_identities_pool_idx", "source", "status"),
        Index("crawl_identities_lease_idx", "lease_expires_at",
              postgresql_where=text("lease_token IS NOT NULL")),
    )

    id = Column(Bigint, primary_key=True, autoincrement=True)
    source = Column(Text, nullable=False)
    account_alias = Column(Text, nullable=False)
    status = Column(Text, nullable=False, default="login_required",
                    server_default="login_required")
    automation = Column(Text, nullable=False, default="assisted",
                        server_default="assisted")  # auto | assisted
    egress_ref = Column(Text, nullable=True)            # identity-level egress binding
    credentials_secret_ref = Column(Text, nullable=True)
    session_ref = Column(Text, nullable=True)           # encrypted jar in RustFS
    lease_owner = Column(Text, nullable=True)
    lease_token = Column(Text, nullable=True)
    lease_expires_at = Column(DateTime(timezone=True), nullable=True)
    last_login_at = Column(DateTime(timezone=True), nullable=True)
    last_probe_at = Column(DateTime(timezone=True), nullable=True)
    last_success_at = Column(DateTime(timezone=True), nullable=True)
    consecutive_zero_runs = Column(Integer, nullable=False, default=0,
                                   server_default="0")
    failure_count = Column(Integer, nullable=False, default=0,
                           server_default="0")
    created_at = Column(DateTime(timezone=True), nullable=False,
                        default=_now, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False,
                        default=_now, onupdate=_now, server_default=func.now())

    def toDict(self) -> dict:
        return {
            "id": self.id, "source": self.source,
            "account_alias": self.account_alias, "status": self.status,
            "automation": self.automation, "egress_ref": self.egress_ref,
            "lease_owner": self.lease_owner,
            "lease_expires_at": (self.lease_expires_at.isoformat()
                                 if self.lease_expires_at else None),
            "last_login_at": (self.last_login_at.isoformat()
                              if self.last_login_at else None),
            "last_success_at": (self.last_success_at.isoformat()
                                if self.last_success_at else None),
            "consecutive_zero_runs": self.consecutive_zero_runs,
            "failure_count": self.failure_count,
        }


class CrawlIdentityEvent(Base):
    """Audit event for one identity (crawl_identity_events) — the replayable
    login/probe/lease trail the spec requires. lease_token correlates the
    event with the lease it belongs to."""
    __tablename__ = "crawl_identity_events"

    id = Column(Bigint, primary_key=True, autoincrement=True)
    identity_id = Column(Bigint,
                         ForeignKey("crawl_identities.id", ondelete="CASCADE"),
                         nullable=False)
    kind = Column(Text, nullable=False)
    detail = Column(Text, nullable=True)
    lease_token = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False,
                        default=_now, server_default=func.now())

    # Deployed index (adoption-diff #10); DESC is compared by alembic, hence
    # declared on the column object (placed after the columns it references).
    __table_args__ = (
        CheckConstraint(
            "kind in ('login','probe','small_batch','lease_acquired',"
            "'lease_released','lease_expired','auth_failed','suspect_yield',"
            "'banned','note')",
            name="crawl_identity_events_kind_check"),
        Index("crawl_identity_events_identity_idx", "identity_id",
              created_at.desc()),
    )

    def toDict(self) -> dict:
        return {
            "id": self.id, "identity_id": self.identity_id, "kind": self.kind,
            "detail": self.detail, "lease_token": self.lease_token,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


# --- login stations (login-station-console) -------------------------------------
# One row per login-station launch. Written by the panel/orchestration side
# (station_ops.create_station: launching -> waiting_operator) and by the
# station runtime itself (login_station.py reports completed/failed). Column
# names match the central DDL exactly (station_ops.STATION_DDL is the shared
# source of truth; the fd-industry-data runtime creates it centrally).
STATION_STATUSES = (
    "launching", "waiting_operator", "completed", "failed", "timeout",
    "reclaimed",
)


class CrawlLoginStation(Base):
    """A login station in flight (crawl_login_stations).

    Status machine: launching -> waiting_operator -> completed | failed; the
    orchestration side may close an overdue station as timeout (deadline
    backstop) or reclaimed (operator reclaim / teardown). The identity keeps
    its own five-state machine — a station never touches it beyond events."""
    __tablename__ = "crawl_login_stations"
    __table_args__ = (
        CheckConstraint(
            "status in ('launching','waiting_operator','completed','failed',"
            "'timeout','reclaimed')",
            name="crawl_login_stations_status_check"),
    )

    id = Column(Bigint, primary_key=True, autoincrement=True)
    identity_id = Column(Bigint,
                         ForeignKey("crawl_identities.id", ondelete="CASCADE"),
                         nullable=False)
    source = Column(Text, nullable=False)
    account_alias = Column(Text, nullable=False)
    status = Column(Text, nullable=False, default="launching",
                    server_default="launching")
    proxy_url = Column(Text, nullable=True)     # the identity egress the station dials through
    note = Column(Text, nullable=True)          # job/service/progress notes (runtime overwrites)
    created_at = Column(DateTime(timezone=True), nullable=False,
                        default=_now, server_default=func.now())
    deadline_at = Column(DateTime(timezone=True), nullable=True)
    finished_at = Column(DateTime(timezone=True), nullable=True)

    def toDict(self) -> dict:
        # proxy_url 是带口令的 egress URL（`http://user:pass@host:port`），序列化
        # 出口一律脱敏：面板与日志早就走 mask_proxy_url，这个 toDict 当时只是没人调，
        # 留着原值等于给未来某个调用方备好一条凭据泄漏路径（2026-11-14）。
        from .station_ops import mask_proxy_url
        return {
            "id": self.id, "identity_id": self.identity_id,
            "source": self.source, "account_alias": self.account_alias,
            "status": self.status,
            "proxy_url_masked": mask_proxy_url(self.proxy_url),
            "note": self.note,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "deadline_at": self.deadline_at.isoformat() if self.deadline_at else None,
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
        }


# --- source-discovery pipeline tables (written by source_discovery_tools) ---
# Discovery pipeline tables in the central fd_open_data database (written by
# the internal OpenDataMCP management handlers in source_discovery_tools.py,
# scope data:admin, not registered as MCP tools:
# discover → candidates → analyses → manifests). Column names match the
# deployed central DDL exactly; panel/MCP read paths never write these —
# approval happens through the internal handler source_manifest_decide
# (called by the panel/control API).
# Timestamps are TIMESTAMP WITHOUT TIME ZONE (naive-UTC writer contract), so
# the models use plain DateTime. The approved-manifest -> crawl_sources landed
# linkage is a QUERY-TIME fact (source_name == crawl_sources.source): no FK,
# no schema change (spec source-discovery-pipeline).
MANIFEST_STATUSES = ("draft", "approved", "rejected")


def _now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Discovery(Base):
    """One source-discovery run (a query for new data sources)."""
    __tablename__ = "discoveries"

    id = Column(Integer, primary_key=True, autoincrement=True)
    query = Column(Text, nullable=False)
    query_type = Column(String(16), nullable=False)   # e.g. topic|domain
    status = Column(String(32), nullable=False)
    created_at = Column(DateTime, default=_now_naive)
    updated_at = Column(DateTime, default=_now_naive)

    def toDict(self) -> dict:
        return {
            "id": self.id, "query": self.query, "query_type": self.query_type,
            "status": self.status,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class Candidate(Base):
    """A candidate data source surfaced by one discovery run."""
    __tablename__ = "candidates"

    id = Column(Integer, primary_key=True, autoincrement=True)
    discovery_id = Column(Integer, ForeignKey("discoveries.id"), nullable=False)
    url = Column(Text, nullable=False)
    title = Column(Text, nullable=True)
    description = Column(Text, nullable=True)
    estimated_data_type = Column(String(64), nullable=True)
    score = Column(Integer, nullable=True)
    coverage_status = Column(String(32), nullable=True)
    coverage_details = Column(Text, nullable=True)
    adjusted_score = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=_now_naive)

    def toDict(self) -> dict:
        return {
            "id": self.id, "discovery_id": self.discovery_id, "url": self.url,
            "title": self.title, "description": self.description,
            "estimated_data_type": self.estimated_data_type,
            "score": self.score, "coverage_status": self.coverage_status,
            "coverage_details": self.coverage_details,
            "adjusted_score": self.adjusted_score,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class Analysis(Base):
    """Deep page analysis of one candidate (DOM snapshot, endpoints, tables)."""
    __tablename__ = "analyses"

    id = Column(Integer, primary_key=True, autoincrement=True)
    candidate_id = Column(Integer, ForeignKey("candidates.id"), nullable=False)
    discovery_id = Column(Integer, ForeignKey("discoveries.id"), nullable=False)
    page_url = Column(Text, nullable=False)
    page_title = Column(Text, nullable=True)
    dom_snapshot = Column(Text, nullable=True)
    api_endpoints = Column(Text, nullable=True)
    data_tables = Column(Text, nullable=True)
    download_links = Column(Text, nullable=True)
    forms = Column(Text, nullable=True)
    raw_analysis = Column(Text, nullable=True)
    status = Column(String(32), nullable=False)
    created_at = Column(DateTime, default=_now_naive)

    def toDict(self) -> dict:
        return {
            "id": self.id, "candidate_id": self.candidate_id,
            "discovery_id": self.discovery_id, "page_url": self.page_url,
            "page_title": self.page_title, "status": self.status,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class SourceManifest(Base):
    """A generated crawler manifest awaiting or carrying approval. Its
    source_name links (query-time only) to crawl_sources once landed."""
    __tablename__ = "manifests"

    id = Column(Integer, primary_key=True, autoincrement=True)
    discovery_id = Column(Integer, ForeignKey("discoveries.id"), nullable=False)
    analysis_id = Column(Integer, ForeignKey("analyses.id"), nullable=True)
    manifest_yaml = Column(Text, nullable=False)
    source_name = Column(String(128), nullable=True)
    model_used = Column(String(128), nullable=True)
    status = Column(String(32), nullable=False)  # draft|approved|rejected
    validation_error = Column(Text, nullable=True)
    created_at = Column(DateTime, default=_now_naive)
    updated_at = Column(DateTime, default=_now_naive)

    def toDict(self) -> dict:
        return {
            "id": self.id, "discovery_id": self.discovery_id,
            "analysis_id": self.analysis_id, "manifest_yaml": self.manifest_yaml,
            "source_name": self.source_name, "model_used": self.model_used,
            "status": self.status, "validation_error": self.validation_error,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class Scope(Base):
    """A named retrieval scope (indicator-scope spec): allow-lists over the
    registry/source dimensions. ``rules`` is a single JSON object —
    ``{source_dbs: [], domains: [], semantic_codes: [], native_codes: []}`` —
    CRUD stays atomic and per-item statistics are not needed (design D3)."""
    __tablename__ = "scopes"
    # Uniqueness rides the deployed UNIQUE CONSTRAINT (0004's inline UNIQUE),
    # not a unique index — see reports/adoption-diff.md §3 (scopes 口径裁决).
    __table_args__ = (
        UniqueConstraint("name", name="scopes_name_key"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(128), nullable=False)
    description = Column(Text, nullable=True)
    rules = Column(JSONB, nullable=False, default=dict)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)

    def toDict(self) -> dict:
        return {
            "id": self.id, "name": self.name, "description": self.description,
            "rules": self.rules,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class ScopeBinding(Base):
    """A caller's default scope (design D5): applies when the caller passes no
    explicit scope; ``caller_key`` is an opaque string (token name / panel
    user / integration id) — the deployment decides the granularity."""
    __tablename__ = "scope_bindings"

    caller_key = Column(String(255), primary_key=True)
    scope_name = Column(String(128), nullable=False, index=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)

    def toDict(self) -> dict:
        return {
            "caller_key": self.caller_key, "scope_name": self.scope_name,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class ScopeStat(Base):
    """Per-scope daily hit counters (design D6): one row per (scope, day),
    incremented per scoped retrieval — quantifies the cost saved."""
    __tablename__ = "scope_stats"
    __table_args__ = (
        PrimaryKeyConstraint("scope_name", "day", name="pk_scope_stats_scope_day"),
    )

    scope_name = Column(String(128), nullable=False)
    day = Column(String(10), nullable=False)  # 'YYYY-MM-DD' — portable across PG/SQLite
    calls = Column(Integer, nullable=False, default=0)
    results_returned = Column(Integer, nullable=False, default=0)

    def toDict(self) -> dict:
        return {
            "scope_name": self.scope_name, "day": self.day,
            "calls": self.calls, "results_returned": self.results_returned,
        }


# --- panel operation audit (panel-rbac-i18n-refresh) ----------------------------
# One row per audited panel action: every POST the panel serves (trigger /
# cancel / toggle / save / delete / run-now / capacity / launch / ...) plus the
# login-callback events (success and refusal). Actor attribution is decided by
# the auth middleware: a session caller records sub + display name, a token
# caller records NULL sub and the literal "token". Timestamps follow the
# naive-UTC contract (TIMESTAMP WITHOUT TIME ZONE, writer supplies UTC) — the
# same convention as the discovery-mirror tables above.
AUDIT_OUTCOMES = ("success", "failure")


class PanelActionAudit(Base):
    """Audit trail of panel actions and login events (panel_action_audit).

    Written by the ``audit()`` helper after each POST handler resolves — the
    target id and business outcome are handler-side facts the middleware
    cannot see; write failures are logged and swallowed, never raised. No FK
    to the acted-on rows: the trail must outlive deletions.
    """
    __tablename__ = "panel_action_audit"

    id = Column(Integer, primary_key=True, autoincrement=True)
    actor_sub = Column(String(255), nullable=True)   # session sub; NULL for token actions
    actor_name = Column(String(255), nullable=False) # display name, or "token"
    route = Column(String(255), nullable=False)      # panel route that served the action
    action = Column(String(64), nullable=False)      # trigger/cancel/toggle/save/delete/login/...
    target = Column(String(255), nullable=True)      # acted-on id/name; NULL when not applicable
    outcome = Column(String(16), nullable=False)     # success / failure (AUDIT_OUTCOMES)
    reason = Column(Text, nullable=True)             # failure detail / refusal reason
    ts = Column(DateTime, nullable=False, default=_now_naive, index=True)

    def toDict(self) -> dict:
        return {
            "id": self.id, "actor_sub": self.actor_sub, "actor_name": self.actor_name,
            "route": self.route, "action": self.action, "target": self.target,
            "outcome": self.outcome, "reason": self.reason,
            "ts": self.ts.isoformat() if self.ts else None,
        }


#: Membership reason. ``config`` is operator-set and persistent; ``frequency`` is
#: derived from recent request counts and expires when the symbol leaves the top
#: N; ``none`` means the row exists purely as request accounting — it is not in
#: the pool. Membership is therefore "source is config or frequency", which is
#: why "a row exists" and "is in the pool" are different questions.
PRICE_POOL_SOURCES = ("config", "frequency")
PRICE_POOL_NON_MEMBER = "none"


class PricePoolMember(Base):
    """One entry of the price active pool (price_pool_members).

    The pool answers "which symbols are worth pre-warming" (design D5). Members
    come from two places and both are recorded explicitly, because a symbol that
    is hot today may not be tomorrow and the two reasons behave differently:

    * ``config`` — written by an operator, and it stays until removed;
    * ``frequency`` — derived from recent request counts, and it expires when
      the symbol falls out of the top N.

    Keeping the source as a column (rather than a boolean "is_config") is what
    lets a pool listing tell an operator *why* something is warm — the question
    they actually ask when a symbol they never configured shows up.
    """
    __tablename__ = "price_pool_members"
    __table_args__ = (
        UniqueConstraint("entity_type", "entity_id", name="uq_price_pool_member"),
        CheckConstraint("source in ('config','frequency','none')",
                        name="price_pool_members_source_check"),
        Index("price_pool_members_source_idx", "source"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    entity_type = Column(String(32), nullable=False)
    entity_id = Column(Integer, nullable=False)
    source = Column(String(16), nullable=False,
                    server_default=PRICE_POOL_NON_MEMBER)  # config|frequency|none
    # Request accounting for the frequency source; also a useful freshness
    # signal for configured members (a configured symbol nobody asks for is
    # warm for nothing).
    request_count = Column(BigInteger, nullable=False, default=0,
                           server_default="0")
    last_requested_at = Column(DateTime, nullable=True)
    added_at = Column(DateTime, nullable=False, default=_now_naive)

    def toDict(self) -> dict:
        return {
            "id": self.id, "entity_type": self.entity_type,
            "entity_id": self.entity_id, "source": self.source,
            "request_count": self.request_count,
            "last_requested_at": (self.last_requested_at.isoformat()
                                  if self.last_requested_at else None),
            "added_at": self.added_at.isoformat() if self.added_at else None,
        }


class PriceEmptyInterval(Base):
    """An interval probed upstream and found to hold no data (price_empty_intervals).

    A market holiday looks exactly like a hole: the coverage judgment sees a
    week with no prices and asks upstream, which also has nothing. Without this
    record every read repeats that question — six wasted upstream calls per read
    on a two-year A-share window (measured: Spring Festival, Labour Day,
    National Day). Recording "asked, empty" makes the probe happen once.

    It is also the honest description of the situation: the series does not
    trade there, so the interval is not a gap in *our* copy of anything.
    """
    __tablename__ = "price_empty_intervals"
    __table_args__ = (
        UniqueConstraint("concept_id", "entity_type", "entity_id", "start", "end",
                         name="uq_price_empty_interval"),
        Index("price_empty_intervals_lookup_idx", "concept_id", "entity_type",
              "entity_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    concept_id = Column(Integer, nullable=False)
    entity_type = Column(String(32), nullable=False)
    entity_id = Column(Integer, nullable=False)
    start = Column(String(10), nullable=False)   # 'YYYY-MM-DD'
    end = Column(String(10), nullable=False)
    probed_at = Column(DateTime, nullable=False, default=_now_naive)

    def toDict(self) -> dict:
        return {
            "id": self.id, "concept_id": self.concept_id,
            "entity_type": self.entity_type, "entity_id": self.entity_id,
            "start": self.start, "end": self.end,
            "probed_at": self.probed_at.isoformat() if self.probed_at else None,
        }


class DataRetentionContract(Base):
    """留存契约：某源在某概念族上"留多久、能不能再取"的声明（源 × 族）。

    `establish-data-retention-principle` R1 要求每个源接入时声明它。本表是该声明的
    唯一落点——写入闸门与巡检都读它，**不再读代码里的常量**（常量只作为 bootstrap）。

    为什么挂在族上而不是源上：同一个源内部差异极大。实测 akshare 的 `financials`
    要全历史（退市公司历史用于去幸存者偏差），而 `tenure_days` 只该留当期
    （"今天 − 任职起始日"，逐日重存纯浪费）。挂在源上会把这两件事混成一个决定。

    `family='*'` 表示该源的默认契约，未单列的族回落到它。
    五字段可空：`NULL` = 未声明（进待补清单），与"声明为永久保留"不是一回事。
    """

    __tablename__ = "data_retention_contracts"
    __table_args__ = (
        UniqueConstraint("source", "family", name="uq_retention_contract_scope"),
        Index("ix_retention_contracts_scope", "source", "family"),
        # 0023 建的值域闸：拼错的 'rebuildable' 之类会让淘汰工具静默当成"未声明"而放行。
        CheckConstraint(
            "re_fetch_cost IS NULL OR re_fetch_cost IN ('one_http', 'rebuild', 'impossible')",
            name="ck_retention_re_fetch_cost",
        ),
    )

    id = Column(Integer, primary_key=True)
    source = Column(String(64), nullable=False)
    family = Column(String(64), nullable=False)
    retention_class = Column(String(8))          # P 永久 / F 全历史 / W 滚动窗口 / T 只留当期
    retention_window_days = Column(Integer)
    re_fetchable = Column(Boolean)
    # 重取代价三态（alembic 0023）：'one_http' / 'rebuild' / 'impossible'，NULL = 未声明。
    # 布尔 `re_fetchable` 装不下第三态——`akshare/aum` 可重取但要重算约 47 天，
    # 用 false 写它等于在契约里写一句假话（spec R1 要求的正是这一项）。
    re_fetch_cost = Column(String(16))
    # `rebuild` 的耗时估算（小时）。淘汰工具拒绝时会把小时数报出来，
    # 让人拿"释放多少 MB"去对"重算多少小时"（spec R5）。
    re_fetch_cost_hours = Column(Integer)
    upstream_history_mutable = Column(Boolean)
    volume_budget_mb = Column(Integer)
    # ── 窗口之外的保留必须显式（spec R: "Retention window is business-driven"）──
    # 三列成组：`exempt_until` 未过期 = 该族超窗数据标"保留"；过期或为空 = "可淘汰"。
    # 理由与责任人不是装饰——没有它们就答不上"这条为什么还在"，豁免会变成另一种
    # 沉默保留，正是这条要求要堵的东西。
    exempt_reason = Column(Text)
    exempt_owner = Column(String(128))
    exempt_until = Column(Date)
    note = Column(Text)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    def to_dict(self) -> dict:
        return {
            "source": self.source, "family": self.family,
            "class": self.retention_class, "window_days": self.retention_window_days,
            "re_fetchable": self.re_fetchable,
            "upstream_history_mutable": self.upstream_history_mutable,
            "budget_mb": self.volume_budget_mb,
        }


class CrawlTask(Base):
    """A user-self-serve crawl task (self-serve-crawl-intake, crawl-intake).

    与 ``crawl_sources`` 并列而不是合并：``crawl_sources`` 是团队内容仓源的
    镜像，只有 operator 能写；``crawl_tasks`` 是任意授权 owner 自助提交的抓取
    任务，带 owner 归属。内核只有一份（校验→安全闸→调度→执行→投递），三类
    owner 只在 ``destination`` / ``payer`` 上分叉。

    ``target_spec`` / ``extraction_spec`` 是声明式描述（URL 模板 + 字段↔选择器），
    A 档「从目录挑已有源」时 ``source`` 指向 ``crawl_sources.source``，此时
    ``extraction_spec`` 为空、抽取由该源 manifest 决定。
    """
    __tablename__ = "crawl_tasks"

    id = Column(Bigint, primary_key=True, autoincrement=True)
    # owner 归属：'wire' | 'yizuo' | 'internal'
    owner_kind = Column(String(16), nullable=False)
    owner_id = Column(Text, nullable=False)          # customer_ref / user sub / team
    label = Column(Text)
    # A 档：指向已登记内容仓源；为空则是 B 档用户定义目标
    source = Column(Text)
    target_spec = Column(JSONB, nullable=False)      # {"url_template": ..., ...}
    extraction_spec = Column(JSONB)                  # [{"name","selector","attr"}]
    cadence = Column(Text)                           # NULL = 一次性
    # CustodyProfile 解析结果（resolve 后落列，读取侧不再二次解析）
    destination = Column(Text, nullable=False)       # 'cell:<ref>' / 'sandbox:<sub>' / 'team:<id>'
    payer = Column(Text, nullable=False)             # 'wire' / 'wanxing' / 'none'
    # submitted | running | delivered | failed | rejected | blocked(安全/合规)
    status = Column(Text, nullable=False, default="submitted",
                    server_default="submitted")
    outcome = Column(Text)                           # 交付面结局（ok/ok_empty/...）
    reason = Column(Text)                            # 结构化失败原因/拒绝类别
    safety_verdict = Column(JSONB)                   # 目标安全闸结论
    last_run_id = Column(Bigint)
    created_at = Column(DateTime(timezone=True), nullable=False,
                        default=_now, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False,
                        default=_now, server_default=func.now())

    __table_args__ = (
        Index("ix_crawl_tasks_owner", "owner_kind", "owner_id", "created_at"),
        CheckConstraint(
            "status IN ('submitted','running','delivered','failed',"
            "'rejected','blocked')",
            name="ck_crawl_tasks_status",
        ),
    )

    def toDict(self) -> dict:
        return {
            "id": self.id, "owner_kind": self.owner_kind,
            "owner_id": self.owner_id, "label": self.label,
            "source": self.source, "target_spec": self.target_spec,
            "extraction_spec": self.extraction_spec, "cadence": self.cadence,
            "destination": self.destination, "payer": self.payer,
            "status": self.status, "outcome": self.outcome,
            "reason": self.reason, "safety_verdict": self.safety_verdict,
            "last_run_id": self.last_run_id,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }
