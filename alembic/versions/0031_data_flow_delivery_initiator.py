r"""data_flow_deliveries.initiator — 记每次投递的发起者（notification 2.5 审计）。

为什么加一列
------------
投递历史原本只记 owner/通道/结局，回答得了「发给了谁、成没成」，回答不了
「谁触发了这一轮」。initiator 存发起者主体（如调度器 `scheduler`、或触发
手动执行的操作者 principal），与 owner 同一条记录落库。

Revision ID: 0031_data_flow_delivery_initiator
Revises: 0030_data_flow_deliveries
"""

from alembic import op
import sqlalchemy as sa

revision = "0031_data_flow_delivery_initiator"
down_revision = "0030_data_flow_deliveries"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    op.add_column("data_flow_deliveries",
                  sa.Column("initiator", sa.String(length=255)))


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    op.drop_column("data_flow_deliveries", "initiator")
