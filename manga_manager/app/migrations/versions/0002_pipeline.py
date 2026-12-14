"""pipeline state: alias watch flag, hidden aliases, chapter sources, cover uploads, trash, undo data

Revision ID: 0002
Revises: 0001
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

NOW = sa.text("now()")
EMPTY = sa.text("'[]'::jsonb")


def upgrade() -> None:
    op.add_column("aliases", sa.Column("watch", sa.Boolean, nullable=False, server_default=sa.text("false")))
    op.add_column("updates", sa.Column("moves", pg.JSONB, nullable=False, server_default=EMPTY))
    op.add_column("updates", sa.Column("status", sa.String(10), nullable=False, server_default="active"))
    op.create_table("alias_hidden",
                    sa.Column("title_key", sa.Text, primary_key=True), sa.Column("title", sa.Text, nullable=False))
    op.create_table(
        "chapter_sources",
        sa.Column("series_dir", sa.Text, primary_key=True),
        sa.Column("file_name", sa.Text, primary_key=True),
        sa.Column("chapter_key", sa.Text, nullable=False),
        sa.Column("rank", sa.Integer, nullable=False, server_default="0"),
        sa.Column("suwayomi_id", sa.Integer),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=NOW, nullable=False),
    )
    op.create_table(
        "cover_uploads",
        sa.Column("series_id", sa.Integer, primary_key=True),
        sa.Column("suwayomi_id", sa.Integer, nullable=False),
        sa.Column("image_mtime", sa.Float, nullable=False),
        sa.Column("uploaded_at", sa.DateTime(timezone=True), server_default=NOW, nullable=False),
    )
    op.create_table(
        "trash",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("original_path", sa.Text, nullable=False),
        sa.Column("trash_path", sa.Text, nullable=False),
        sa.Column("series_id", sa.Integer),
        sa.Column("series_name", sa.Text),
        sa.Column("library_id", sa.Integer),
        sa.Column("size", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("reason", sa.Text),
        sa.Column("deleted_at", sa.DateTime(timezone=True), server_default=NOW, nullable=False),
        sa.Column("restored_at", sa.DateTime(timezone=True)),
    )


def downgrade() -> None:
    for table in ("trash", "cover_uploads", "chapter_sources", "alias_hidden"):
        op.drop_table(table)
    op.drop_column("updates", "status")
    op.drop_column("updates", "moves")
    op.drop_column("aliases", "watch")
