"""edge pairing: bind keys and tokens to one provider.

Revision ID: 0036_edge_key_provider_binding
Revises: 0035_policy_runs_single_flight

Change: fix-edge-key-provider-binding. Existing rows stay NULL and fail closed
on the write path until re-paired.
"""
from alembic import op
import sqlalchemy as sa

revision = "0036_edge_key_provider_binding"
down_revision = "0035_policy_runs_single_flight"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    for table in ("edge_pairing_tokens", "edge_connector_keys"):
        op.add_column(table, sa.Column("provider_name", sa.String(length=128)))
        op.create_index(f"ix_{table}_provider_name", table, ["provider_name"])


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    for table in ("edge_pairing_tokens", "edge_connector_keys"):
        op.drop_index(f"ix_{table}_provider_name", table_name=table)
        op.drop_column(table, "provider_name")
