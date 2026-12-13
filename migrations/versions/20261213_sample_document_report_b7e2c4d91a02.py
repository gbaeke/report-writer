"""sample definition with source documents

A Q3 business review written from three documents in samples/ (a PDF, a Word file and an Excel sheet about a
fictional company), so the documents feature can be tried with one click. Data only.

Revision ID: b7e2c4d91a02
Revises: 0ec131ad36ea
Create Date: 2026-12-13 18:30:00
"""

from collections.abc import Sequence
from pathlib import Path

import sqlalchemy as sa
from alembic import op

from report_writer.documents import to_markdown

revision: str = "b7e2c4d91a02"
down_revision: str | None = "0ec131ad36ea"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NAME = "Northwind Q3 business review"
SAMPLES = Path(__file__).resolve().parents[2] / "samples"
FILES = {
    "Q3 financial summary.pdf": "application/pdf",
    "Customer survey Q3.docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "Site rollout Q3.xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


def upgrade() -> None:
    conn = op.get_bind()
    definition_id = conn.execute(
        sa.text(
            "INSERT INTO report_definitions (name, report_type, topic, audience, tone, length_words, sections, "
            "guidance, allow_questions, owner) VALUES (:name, :type, :topic, :audience, :tone, :words, "
            "CAST(:sections AS json), :guidance, false, 'demo') RETURNING id"
        ),
        {
            "name": NAME,
            "type": "Business review",
            "topic": "Northwind Charging's third quarter of 2026: results, customers and the site rollout",
            "audience": "The board of directors",
            "tone": "Factual and concise",
            "words": 900,
            "sections": '["Financial results", "Customers", "Site rollout", "Risks and next steps"]',
            "guidance": "Use only the attached documents for figures. Compare with Q2 where the documents allow it.",
        },
    ).scalar_one()
    for name, content_type in FILES.items():
        data = (SAMPLES / name).read_bytes()
        conn.execute(
            sa.text(
                "INSERT INTO source_files (definition_id, name, content_type, size, data, markdown) "
                "VALUES (:definition_id, :name, :content_type, :size, :data, :markdown)"
            ),
            {
                "definition_id": definition_id,
                "name": name,
                "content_type": content_type,
                "size": len(data),
                "data": data,
                "markdown": to_markdown(name, data),
            },
        )


def downgrade() -> None:
    op.execute(sa.text("DELETE FROM report_definitions WHERE name = :name").bindparams(name=NAME))
