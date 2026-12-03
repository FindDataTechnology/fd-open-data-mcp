"""回填概念家族归属：物化缺失家族 + 给无家族的非废弃概念补 concept_code。

问题（2026-12-04 生产实测）：`concepts` 里 977 个非废弃概念 `concept_code IS NULL`
（无家族），`concept_families` 只有 20 行而协议词表声明 30 个族；另有 4 个族
（TradeFlow/PolicyNotice/PortCalls/FxRate）被概念引用却从未物化。消费面因此静默丢数据
（`list_concepts(concept_family=…)` 过滤掉全部无家族概念）。

本迁移只做两件事，全部复用 `semantic/concepts.py` 的既有机器
（`materialize_family` / `assign_family` / `derive_family_code`），不新造规则：
  1. 把协议词表声明的家族全部物化（幂等 upsert）；
  2. 给每个非废弃、`concept_code` 为 NULL/空 的概念按 D4 规则推出家族并写回。

**废弃行（1609 行历史）不动**——本 change 的非目标。

可逆性：升级时把「本次回填了哪些 concept id → 写成什么家族」和「本次新建了哪些家族行」
记进两张账本表，降级据此把概念改回 NULL、删除本次新建且已无人引用的家族，再删账本。
账本是迁移私有表（无模型），须与 alembic/env.py 的 `_EXTERNALLY_OWNED_NO_MODEL` 保持一致，
否则 `alembic check` 会把它们当成模型漂移要求 DROP。

Revision ID: 0033_concept_family_integrity
Revises: 0032_provider_plane, 0030_revision_kind_pruned
"""

from alembic import op
import sqlalchemy as sa

revision = "0033_concept_family_integrity"
# 合并点：origin/main 上 0030_revision_kind_pruned（fix-vintage-false-absent）
# 与 0030_data_flow_deliveries→0032 是两条并行链，若不在此汇合 alembic 会有两个 head。
down_revision = ("0032_provider_plane", "0030_revision_kind_pruned")
branch_labels = None
depends_on = None

_CONCEPT_LOG = "concept_family_backfill_log"
_FAMILY_LOG = "concept_family_backfill_family_log"


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        # SQLite 测试库按 models 建表、不走这条迁移（与 0022 同款取舍）。
        return

    from fd_open_data_mcp.semantic.concepts import backfill_concept_families

    bind.execute(sa.text(
        f"CREATE TABLE IF NOT EXISTS {_CONCEPT_LOG} ("
        " concept_id INTEGER PRIMARY KEY,"
        " new_family_code VARCHAR(128) NOT NULL)"
    ))
    bind.execute(sa.text(
        f"CREATE TABLE IF NOT EXISTS {_FAMILY_LOG} ("
        " code VARCHAR(128) PRIMARY KEY)"
    ))

    # join_transaction_mode=create_savepoint: 本会话只加入 alembic 外层事务，
    # 不自己 commit（否则会把迁移事务提前结束）。
    from sqlalchemy.orm import Session
    with Session(bind=bind, join_transaction_mode="create_savepoint") as session:
        result = backfill_concept_families(session)
        for code in result["family_codes_created"]:
            session.execute(
                sa.text(f"INSERT INTO {_FAMILY_LOG} (code) VALUES (:c) "
                        "ON CONFLICT (code) DO NOTHING"),
                {"c": code},
            )
        for row in result["backfilled"]:
            session.execute(
                sa.text(f"INSERT INTO {_CONCEPT_LOG} (concept_id, new_family_code) "
                        "VALUES (:id, :code) ON CONFLICT (concept_id) DO NOTHING"),
                {"id": row["id"], "code": row["concept_code"]},
            )
        # create_savepoint: commit releases the savepoint (keeps the work in
        # alembic's outer transaction) instead of rolling it back on close.
        session.commit()


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    # 只把「本次回填、且之后没人改过」的概念改回 NULL；随后删除本次新建的家族行
    # （含派生出的 family-of-one 与物化的词表族）。顺序不能反：先撤引用，再删家族。
    # 被既有概念引用的族（如 TradeFlow）也一并删掉——这正是回到迁移前「引用存在但
    # 族未物化」的孤儿态；精确可逆优先于保住迁移期间的临时修复。
    bind.execute(sa.text(
        f"UPDATE concepts SET concept_code = NULL "
        f"WHERE id IN (SELECT concept_id FROM {_CONCEPT_LOG}) "
        f"AND concept_code = ("
        f"  SELECT new_family_code FROM {_CONCEPT_LOG} l WHERE l.concept_id = concepts.id)"
    ))
    bind.execute(sa.text(
        f"DELETE FROM concept_families WHERE code IN (SELECT code FROM {_FAMILY_LOG})"
    ))
    bind.execute(sa.text(f"DROP TABLE IF EXISTS {_CONCEPT_LOG}"))
    bind.execute(sa.text(f"DROP TABLE IF EXISTS {_FAMILY_LOG}"))
