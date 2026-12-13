"""sample report definitions

Three definitions so the demo starts with one click. Data only: the schema is in the previous migration.

Revision ID: a1c3e5f70001
Revises: 2714671a1127
Create Date: 2026-12-13 15:20:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a1c3e5f70001"
down_revision: str | None = "2714671a1127"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SAMPLE_NAMES = ["Durable agents briefing", "EV charging market overview", "Checkout outage incident report"]

definitions = sa.table(
    "report_definitions",
    sa.column("name", sa.String),
    sa.column("report_type", sa.String),
    sa.column("topic", sa.Text),
    sa.column("audience", sa.String),
    sa.column("tone", sa.String),
    sa.column("length_words", sa.Integer),
    sa.column("sections", sa.JSON),
    sa.column("guidance", sa.Text),
    sa.column("allow_questions", sa.Boolean),
    sa.column("owner", sa.String),
)


def upgrade() -> None:
    op.bulk_insert(
        definitions,
        [
            {
                "name": SAMPLE_NAMES[0],
                "report_type": "Technical briefing",
                "topic": "Durable execution for AI agents: why checkpointing matters in production",
                "audience": "Engineering leads",
                "tone": "Practical and concrete",
                "length_words": 900,
                "sections": [],
                "guidance": "Decide the outline yourself (4 to 6 sections). Include one short example.",
                "allow_questions": True,
                "owner": "demo",
            },
            {
                "name": SAMPLE_NAMES[1],
                "report_type": "Market overview",
                "topic": "Public EV charging in Belgium",
                "audience": "Management team",
                "tone": "Neutral, business-like",
                "length_words": 1200,
                "sections": ["Market size and growth", "Key players", "Regulation", "Opportunities", "Risks"],
                "guidance": "Use round numbers and mark every estimate as an estimate. Ask which region to focus on "
                "if that matters for the conclusions.",
                "allow_questions": True,
                "owner": "demo",
            },
            {
                "name": SAMPLE_NAMES[2],
                "report_type": "Incident report",
                "topic": "A 45-minute checkout outage caused by an expired TLS certificate on the payments gateway",
                "audience": "Customers and the support team",
                "tone": "Clear and accountable, no blame",
                "length_words": 700,
                "sections": ["Summary", "Timeline", "Root cause", "Impact", "What we are changing"],
                "guidance": "Invent plausible times for the timeline, in UTC.",
                "allow_questions": False,
                "owner": "demo",
            },
        ],
    )


def downgrade() -> None:
    op.execute(definitions.delete().where(definitions.c.name.in_(SAMPLE_NAMES)))
