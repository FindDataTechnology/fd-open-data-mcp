r"""dataflows: failed-round retry + read-leg honesty (3 changes combined).

Why
---
Three data-flow-steward changes landed together:
1. dataflow-failed-round-keeps-slot: last_run_at only advances on success;
   last_attempt_at tracks every attempt; consecutive_failures + missed.
2. dataflow-nothing-sent-is-not-ok: outcome judgment catches nothing_delivered.
3. dataflow-read-leg-honesty: reader returns empty_reason + staleness.

Revision ID: 0037_dataflow_steward_v2
Revises: 0036_edge_key_provider_binding
"""

from alembic import op
import sqlalchemy as sa

revision = "0037_dataflow_steward_v2"
down_revision = "0036_edge_key_provider_binding"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    op.add_column("data_flows",
                  sa.Column("last_attempt_at", sa.DateTime(timezone=True)))
    op.add_column("data_flows",
                  sa.Column("missed", sa.Integer(), server_default="0"))
    op.add_column("data_flows",
                  sa.Column("consecutive_failures", sa.Integer(),
                            server_default="0"))
    op.add_column("data_flows",
                  sa.Column("last_missed_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    op.drop_column("data_flows", "last_missed_at")
    op.drop_column("data_flows", "consecutive_failures")
    op.drop_column("data_flows", "missed")
    op.drop_column("data_flows", "last_attempt_at")
