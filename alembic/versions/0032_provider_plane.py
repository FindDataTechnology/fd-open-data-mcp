"""provider plane — placement/credential declarations, BYOK keys, edge pairing.

Revision ID: 0032_provider_plane
Revises: 0031_data_flow_delivery_initiator

Change: unify-data-provider-plane. Backward compatible: existing sources get
cloud/hub/data, so every pre-change manifest keeps its behavior.
"""
from alembic import op
import sqlalchemy as sa

revision = "0032_provider_plane"
down_revision = "0031_data_flow_delivery_initiator"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    op.add_column("sources", sa.Column("placement", sa.String(length=8),
                                       nullable=False, server_default="cloud"))
    op.add_column("sources", sa.Column("credential", sa.String(length=8),
                                       nullable=False, server_default="hub"))
    op.add_column("sources", sa.Column("provider_kind", sa.String(length=16),
                                       nullable=False, server_default="data"))

    op.create_table(
        "provider_credentials",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("caller_key", sa.String(length=255), nullable=False),
        sa.Column("provider_name", sa.String(length=128), nullable=False),
        sa.Column("ciphertext", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.UniqueConstraint("caller_key", "provider_name", name="uq_provider_credential"),
    )
    op.create_index("ix_provider_credentials_caller_key", "provider_credentials", ["caller_key"])

    op.create_table(
        "edge_pairing_tokens",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("label", sa.String(length=128)),
        sa.Column("expires_at", sa.DateTime()),
        sa.Column("used_at", sa.DateTime()),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
    )
    op.create_index("ix_edge_pairing_tokens_token_hash", "edge_pairing_tokens", ["token_hash"],
                    unique=True)

    op.create_table(
        "edge_connector_keys",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("key_hash", sa.String(length=64), nullable=False),
        sa.Column("label", sa.String(length=128)),
        sa.Column("revoked_at", sa.DateTime()),
        sa.Column("last_seen_at", sa.DateTime()),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
    )
    op.create_index("ix_edge_connector_keys_key_hash", "edge_connector_keys", ["key_hash"],
                    unique=True)

    op.create_table(
        "edge_provider_state",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("provider_name", sa.String(length=128), nullable=False),
        sa.Column("last_outcome", sa.String(length=32)),
        sa.Column("last_error", sa.Text()),
        sa.Column("last_seen_at", sa.DateTime()),
    )
    op.create_index("ix_edge_provider_state_provider_name", "edge_provider_state", ["provider_name"],
                    unique=True)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    op.drop_table("edge_provider_state")
    op.drop_table("edge_connector_keys")
    op.drop_table("edge_pairing_tokens")
    op.drop_table("provider_credentials")
    op.drop_column("sources", "provider_kind")
    op.drop_column("sources", "credential")
    op.drop_column("sources", "placement")
