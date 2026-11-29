"""Pin the selected Live configuration and record provider cache usage."""

import sqlalchemy as sa
from alembic import op

revision = "0009_live_provider"
down_revision = "0008_delivery"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("runs", sa.Column("live_profile", sa.String(64), nullable=True))
    op.add_column("worker_heartbeats", sa.Column("live_profile", sa.String(64), nullable=True))
    op.add_column("agent_runs", sa.Column("cached_tokens", sa.Integer(), nullable=True))


def downgrade():
    op.drop_column("agent_runs", "cached_tokens")
    op.drop_column("worker_heartbeats", "live_profile")
    op.drop_column("runs", "live_profile")
