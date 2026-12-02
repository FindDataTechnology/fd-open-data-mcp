r"""data_flows — 用户长期维护的「数据流」（data-flow-steward 2.1）。

绑定：监控目标 + 来源解析 + 刷新节奏 + 投递目标 + 看板；owner 作用域，与
crawl_tasks 同 custody 口径。agent 建/改此记录，平台定时器每轮执行。

Revision ID: 0029_data_flows
Revises: 0028_crawl_result_rows
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0029_data_flows"
down_revision = "0028_crawl_result_rows"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    op.create_table(
        "data_flows",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("owner_kind", sa.String(length=16), nullable=False),
        sa.Column("owner_id", sa.Text(), nullable=False),
        sa.Column("label", sa.Text()),
        sa.Column("target", JSONB(), nullable=False),
        sa.Column("source_kind", sa.String(length=16), nullable=False,
                  server_default="existing"),
        sa.Column("source_ref", sa.Text()),
        sa.Column("cadence", sa.Text()),
        sa.Column("delivery_targets", JSONB(), nullable=False,
                  server_default="[]"),
        sa.Column("dashboard_ref", sa.Text()),
        sa.Column("status", sa.String(length=16), nullable=False,
                  server_default="active"),
        sa.Column("last_run_at", sa.DateTime(timezone=True)),
        sa.Column("last_outcome", sa.Text()),
        sa.Column("last_error", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True),
                  server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True),
                  server_default=sa.text("now()"), nullable=False),
    )
    op.create_index("ix_data_flows_owner", "data_flows",
                    ["owner_kind", "owner_id", "created_at"])


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    op.drop_index("ix_data_flows_owner", table_name="data_flows")
    op.drop_table("data_flows")
