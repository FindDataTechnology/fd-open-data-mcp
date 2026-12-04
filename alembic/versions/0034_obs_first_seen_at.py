"""给 semantic_observations 加首次写入时点 first_seen_at。

vintage 回放要把「首条修订替换掉的 old_value」当作 as_of 时的值返回，前提是该点
在 as_of 前已经存在。`fetched_at` 会被幂等重取 bump、被修订覆盖，不能作证；本列
在 INSERT 时由 server default 填 now()，upsert 的 ON CONFLICT DO UPDATE 不碰它。

历史行**不回填**（没有可信来源）→ NULL，读路径据此报 vintage_unavailable，而不是
拿 fetched_at 猜测。既有数据里凡是命中「首条修订旧值」路径的点会暂时降级为
unavailable，直到它们因重取而拿到 first_seen_at；这是有意的：证据不足就不许断言。

Revision ID: 0034_obs_first_seen_at
Revises: 0033_concept_family_integrity
"""

from alembic import op
import sqlalchemy as sa

revision = "0034_obs_first_seen_at"
down_revision = "0033_concept_family_integrity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        # SQLite 测试库按 models 建表、不走迁移（与 0022/0033 同款取舍）。
        return
    op.add_column(
        "semantic_observations",
        sa.Column("first_seen_at", sa.DateTime(), nullable=True,
                  server_default=sa.func.now()),
    )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    op.drop_column("semantic_observations", "first_seen_at")
