r"""crawl_result_rows — 自助抓取任务的产出逐行落库（self-serve-crawl-intake 调用面）。

为什么单独一张表
----------------
抓取产出原先只由 custody 适配器写到文件，部署里没有持久卷、也没有读取工具——数据
抓到了却调不到、且重启即失。本表是「可调用的持久归宿」：(task_id, seq) 主键，
交付时与 custody 写文件同事务落行；`crawl_result` 读取工具按 crawl_tasks 的
owner 归属做隔离。canonical 观测永不在此表。

Revision ID: 0028_crawl_result_rows
Revises: 0027_crawl_tasks
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0028_crawl_result_rows"
down_revision = "0027_crawl_tasks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    op.create_table(
        "crawl_result_rows",
        sa.Column("task_id", sa.BigInteger(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("data", JSONB(), nullable=False),
        sa.ForeignKeyConstraint(["task_id"], ["crawl_tasks.id"],
                                ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("task_id", "seq", name="crawl_result_rows_pkey"),
    )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    op.drop_table("crawl_result_rows")
