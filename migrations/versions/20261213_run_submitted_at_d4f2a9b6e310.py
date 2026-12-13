"""Admission: when a run was handed to the scheduler (empty while it waits in the app's queue)."""

import sqlalchemy as sa
from alembic import op

revision = "d4f2a9b6e310"
down_revision = "c321e8a61b42"


def upgrade() -> None:
    op.add_column("runs", sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True))
    op.execute("UPDATE runs SET submitted_at = created_at")  # every existing run went straight to the scheduler


def downgrade() -> None:
    op.drop_column("runs", "submitted_at")
