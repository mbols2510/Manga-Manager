"""tools: collection rules, tracked members and run history

Revision ID: 0005
Revises: 0002
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

NOW = sa.text("now()")
EMPTY = sa.text("'[]'::jsonb")


def upgrade() -> None:
    op.create_table(
        "collection_rules",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("keywords", pg.JSONB, nullable=False, server_default=EMPTY),
        sa.Column("fields", pg.JSONB, nullable=False, server_default=EMPTY),
        sa.Column("match", sa.String(10), nullable=False, server_default="contains"),
        sa.Column("collection_id", sa.Integer, nullable=False),
        sa.Column("enabled", sa.Boolean, nullable=False, server_default=sa.text("true")),
        sa.Column("remove_stale", sa.Boolean, nullable=False, server_default=sa.text("false")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=NOW, nullable=False),
        sa.CheckConstraint("match IN ('contains','exact','regex')", name="ck_collection_rules_match"),
    )
    op.create_table(
        "collection_members",
        sa.Column("rule_id", sa.Integer, sa.ForeignKey("collection_rules.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("series_id", sa.Integer, primary_key=True),
        sa.Column("collection_id", sa.Integer, nullable=False),
        sa.Column("series_name", sa.Text, nullable=False),
        sa.Column("added_at", sa.DateTime(timezone=True), server_default=NOW, nullable=False),
    )
    op.create_table(
        "collection_runs",
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column("started_at", sa.DateTime(timezone=True), server_default=NOW, nullable=False),
        sa.Column("trigger", sa.String(20), nullable=False, server_default="manual"),
        sa.Column("dry_run", sa.Boolean, nullable=False, server_default=sa.text("false")),
        sa.Column("status", sa.String(10), nullable=False, server_default="ok"),
        sa.Column("series_scanned", sa.Integer, nullable=False, server_default="0"),
        sa.Column("duration_s", sa.Float, nullable=False, server_default="0"),
        sa.Column("results", pg.JSONB, nullable=False, server_default=EMPTY),
        sa.Column("error", sa.Text),
    )


def downgrade() -> None:
    op.drop_table("collection_runs")
    op.drop_table("collection_members")
    op.drop_table("collection_rules")
