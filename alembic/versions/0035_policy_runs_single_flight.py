"""policy_runs 单飞占位的部分唯一索引。

启动策略前先 INSERT 一条 running 占位行；部分唯一索引（policy_id WHERE
status='running'）让并发的第二个触发在 INSERT 时直接冲突，而不是两边都先 SELECT
到「无 open run」再各自插入 → 双 Job。NULL policy_id（adhoc）不受约束。

升级前先收敛历史重复：同一 policy 若已有多条 running（旧竞态留下的），保留最新的
一条，其余标 stalled（可被回收器/探针正常处理），否则唯一索引建不上。

Revision ID: 0035_policy_runs_single_flight
Revises: 0034_obs_first_seen_at
"""

from alembic import op
import sqlalchemy as sa

revision = "0035_policy_runs_single_flight"
down_revision = "0034_obs_first_seen_at"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        # SQLite 测试库按 models 建表、不走迁移（与 0022/0033/0034 同款取舍）。
        return
    bind.execute(sa.text("""
        UPDATE policy_runs p
           SET status = 'stalled',
               finished_at = now(),
               detail = COALESCE(detail, '') ||
                        ' [migration 0035: duplicate open run closed, keeping the newest]'
         WHERE p.status = 'running'
           AND p.policy_id IS NOT NULL
           AND EXISTS (
                SELECT 1 FROM policy_runs q
                 WHERE q.policy_id = p.policy_id
                   AND q.status = 'running'
                   AND (q.started_at, q.id) > (p.started_at, p.id))
    """))
    op.create_index(
        "uq_policy_runs_one_open", "policy_runs", ["policy_id"], unique=True,
        postgresql_where=sa.text("status = 'running'"),
    )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    op.drop_index("uq_policy_runs_one_open", table_name="policy_runs")
