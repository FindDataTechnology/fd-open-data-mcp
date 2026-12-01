r"""crawl_tasks — 用户自助抓取任务（self-serve-crawl-intake 1.2）。

为什么单开一张表
----------------
``crawl_sources`` 是团队内容仓源的镜像，写路径是 operator；用户自助抓取是另一类
作者（任意授权 owner）、另一套权限与落点。二者并列而非合并，避免把用户任务混进
团队源清单、避免权限单一化。落点由 ``destination``/``payer`` 决定（resolve 后写入），
内核拒绝把用户任务写 canonical。

Revision ID: 0027_crawl_tasks
Revises: 0026_run_progress
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0027_crawl_tasks"
down_revision = "0026_run_progress"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        # 列在 models 里声明，sqlite 由 create_all 建；迁移链空转（既有约定）。
        return
    op.create_table(
        "crawl_tasks",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("owner_kind", sa.String(length=16), nullable=False),
        sa.Column("owner_id", sa.Text(), nullable=False),
        sa.Column("label", sa.Text(), nullable=True),
        sa.Column("source", sa.Text(), nullable=True),
        sa.Column("target_spec", JSONB(), nullable=False),
        sa.Column("extraction_spec", JSONB(), nullable=True),
        sa.Column("cadence", sa.Text(), nullable=True),
        sa.Column("destination", sa.Text(), nullable=False),
        sa.Column("payer", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False,
                  server_default="submitted"),
        sa.Column("outcome", sa.Text(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("safety_verdict", JSONB(), nullable=True),
        sa.Column("last_run_id", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True),
                  server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True),
                  server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "status IN ('submitted','running','delivered','failed',"
            "'rejected','blocked')",
            name="ck_crawl_tasks_status",
        ),
    )
    op.create_index("ix_crawl_tasks_owner", "crawl_tasks",
                    ["owner_kind", "owner_id", "created_at"])


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    op.drop_index("ix_crawl_tasks_owner", table_name="crawl_tasks")
    op.drop_table("crawl_tasks")
