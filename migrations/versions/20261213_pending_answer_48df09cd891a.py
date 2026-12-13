"""Keep an answer until the run can resume within the admission limits."""

import sqlalchemy as sa
from alembic import op

revision = "48df09cd891a"
down_revision = "02f56bd9d22f"


def upgrade() -> None:
    op.add_column("runs", sa.Column("pending_answer", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("runs", "pending_answer")
