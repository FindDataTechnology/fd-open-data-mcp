r"""data_flow_deliveries — 数据流逐条投递历史（data-flow-steward 4.3 审计）。

为什么单独一张表
----------------
`data_flows.last_outcome/last_error` 只留整轮最后结局，一次投递的各通道结局
（sent/failed/skipped）与目标、原因都丢失。本表每次投递逐条落一行，owner 反
规范化存储以便 owner 作用域查询免 join；随 flow 删除级联清理。

Revision ID: 0030_data_flow_deliveries
Revises: 0029_data_flows
"""

from alembic import op
import sqlalchemy as sa

revision = "0030_data_flow_deliveries"
down_revision = "0029_data_flows"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    op.create_table(
        "data_flow_deliveries",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("flow_id", sa.BigInteger(), nullable=False),
        sa.Column("owner_kind", sa.String(length=16), nullable=False),
        sa.Column("owner_id", sa.Text(), nullable=False),
        sa.Column("channel", sa.String(length=16), nullable=False),
        sa.Column("target", sa.Text()),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("error", sa.Text()),
        sa.Column("message_digest", sa.String(length=64)),
        sa.Column("created_at", sa.DateTime(timezone=True),
                  server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["flow_id"], ["data_flows.id"],
                                ondelete="CASCADE"),
    )
    op.create_index("ix_data_flow_deliveries_flow", "data_flow_deliveries",
                    ["flow_id", "created_at"])
    op.create_index("ix_data_flow_deliveries_owner", "data_flow_deliveries",
                    ["owner_kind", "owner_id", "created_at"])


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    op.drop_index("ix_data_flow_deliveries_owner", table_name="data_flow_deliveries")
    op.drop_index("ix_data_flow_deliveries_flow", table_name="data_flow_deliveries")
    op.drop_table("data_flow_deliveries")
