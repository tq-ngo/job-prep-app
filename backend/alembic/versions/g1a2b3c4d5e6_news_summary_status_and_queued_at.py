"""add summary_status and queued_at to news_articles

Revision ID: g1a2b3c4d5e6
Revises: f6a7b8c9d0e1
Create Date: 2026-12-02 21:18:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
import sqlmodel


# revision identifiers, used by Alembic.
revision: str = "g1a2b3c4d5e6"
down_revision: Union[str, Sequence[str], None] = "a7b8c9d0e1f2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add summary lifecycle state and claim timestamp to news_articles."""
    op.add_column(
        "news_articles",
        sa.Column("queued_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "news_articles",
        sa.Column("summary_status", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
    )
    op.execute(
        "UPDATE news_articles SET summary_status = CASE "
        "WHEN enriched_at IS NOT NULL THEN 'enriched' "
        "ELSE 'raw' END"
    )
    op.alter_column(
        "news_articles",
        "summary_status",
        nullable=False,
        server_default="raw",
    )
    op.create_check_constraint(
        "ck_news_articles_summary_status",
        "news_articles",
        "summary_status IN ('raw', 'queued', 'enriched', 'fallback', 'failed')",
    )
    op.create_index(
        "ix_news_articles_summary_status",
        "news_articles",
        ["summary_status", "scraped_at"],
        unique=False,
    )


def downgrade() -> None:
    """Revert news_articles summary lifecycle columns and constraints."""
    op.drop_index("ix_news_articles_summary_status", table_name="news_articles")
    op.drop_constraint("ck_news_articles_summary_status", "news_articles", type_="check")
    op.drop_column("news_articles", "summary_status")
    op.drop_column("news_articles", "queued_at")
