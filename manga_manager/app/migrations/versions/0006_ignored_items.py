"""libraries page: Kavita libraries / Suwayomi categories the admin chose to ignore

The Suwayomi "Default" category (id 0, built into Suwayomi, not a place manga are filed) starts out ignored.
Kavita has no built-in default library.

Revision ID: 0006
Revises: 0005
"""
from alembic import op
import sqlalchemy as sa

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    table = op.create_table(
        "ignored_items",
        sa.Column("source", sa.String(10), nullable=False),
        sa.Column("external_id", sa.String(100), nullable=False),
        sa.Column("name", sa.Text, nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("source", "external_id"),
        sa.CheckConstraint("source IN ('kavita','suwayomi')", name="ck_ignored_items_source"),
    )
    op.bulk_insert(table, [{"source": "suwayomi", "external_id": "0", "name": "Default"}])


def downgrade() -> None:
    op.drop_table("ignored_items")
