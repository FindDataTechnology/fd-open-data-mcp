"""allow revision_kind='pruned' — retention prune leaves an honest marker.

fix-vintage-false-absent: deleting a point's only overwrite revision used to
make as-of replay fall back to ``fetched_at`` and assert ``absent``. The prune
now writes a ``pruned`` marker so replay reports ``vintage_unavailable``.

Revision ID: 0030_revision_kind_pruned
Revises: 0029_data_flows
"""

from alembic import op
import sqlalchemy as sa

revision = "0030_revision_kind_pruned"
down_revision = "0029_data_flows"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    op.drop_constraint("ck_obs_revision_kind", "observation_revisions",
                       type_="check")
    op.create_check_constraint(
        "ck_obs_revision_kind", "observation_revisions",
        "revision_kind IN ('overwrite','batch','pruned')",
    )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    op.drop_constraint("ck_obs_revision_kind", "observation_revisions",
                       type_="check")
    op.create_check_constraint(
        "ck_obs_revision_kind", "observation_revisions",
        "revision_kind IN ('overwrite','batch')",
    )
