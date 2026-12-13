"""Keep the title and executive summary for reassembly after a section changes."""

import sqlalchemy as sa
from alembic import op

revision = "c321e8a61b42"
down_revision = "b9dadad80580"


def upgrade() -> None:
    op.add_column("runs", sa.Column("report_header", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("runs", "report_header")
