"""initial v4 schema

Revision ID: 0001
Revises:
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

NOW = sa.text("now()")
EMPTY = sa.text("'[]'::jsonb")


def ts(name, **kw):
    return sa.Column(name, sa.DateTime(timezone=True), server_default=NOW, nullable=False, **kw)


def upgrade() -> None:
    op.create_table(
        "libraries",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("category_rule", sa.String(200), nullable=False, unique=True),
        sa.Column("kavita_library_id", sa.Integer),
        sa.Column("path", sa.Text, nullable=False),
        sa.Column("type", sa.String(10), nullable=False, server_default="manga"),
        sa.Column("notify_topic", sa.String(200)),
        sa.Column("enabled", sa.Boolean, nullable=False, server_default=sa.text("true")),
        ts("created_at"), ts("updated_at"),
        sa.CheckConstraint("type IN ('manga','novel','fanfic')", name="ck_libraries_type"),
    )
    op.create_table(
        "settings",
        sa.Column("key", sa.String(120), primary_key=True),
        sa.Column("value", pg.JSONB, nullable=False),
        ts("updated_at"),
    )
    op.create_table(
        "users",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("username", sa.String(80), nullable=False),
        sa.Column("password_hash", sa.Text, nullable=False),
        sa.Column("role", sa.String(10), nullable=False, server_default="viewer"),
        ts("created_at"),
        sa.CheckConstraint("role IN ('viewer','admin')", name="ck_users_role"),
    )
    op.create_index("idx_users_username_ci", "users", [sa.text("lower(username)")], unique=True)
    op.create_table(
        "aliases",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("suwayomi_title", sa.Text, nullable=False),
        sa.Column("kavita_name", sa.Text, nullable=False),
        sa.Column("rank", sa.Integer, nullable=False, server_default="0"),
        sa.Column("updated_by", sa.String(80)),
        ts("updated_at"),
    )
    op.create_index("idx_aliases_ci", "aliases", [sa.text("lower(suwayomi_title)")], unique=True)
    op.create_table(
        "runs",
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column("job", sa.String(80), nullable=False),
        ts("started_at"),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("status", sa.String(12), nullable=False, server_default="running"),
        sa.Column("moved", sa.Integer, nullable=False, server_default="0"),
        sa.Column("covers", sa.Integer, nullable=False, server_default="0"),
        sa.Column("message", sa.Text),
        sa.Column("details", pg.JSONB),
    )
    op.create_table(
        "updates",
        sa.Column("id", sa.BigInteger, primary_key=True),
        ts("created_at"),
        sa.Column("run_id", sa.BigInteger, sa.ForeignKey("runs.id", ondelete="SET NULL")),
        sa.Column("library_id", sa.Integer, sa.ForeignKey("libraries.id", ondelete="SET NULL")),
        sa.Column("title", sa.Text, nullable=False),
        sa.Column("media", sa.String(10), nullable=False, server_default="manga"),
        sa.Column("is_new", sa.Boolean, nullable=False),
        sa.Column("chapters", pg.JSONB, nullable=False, server_default=EMPTY),
        sa.Column("source", sa.Text),
        sa.Column("suwayomi_id", sa.Integer),
        sa.Column("kavita_series_id", sa.Integer),
        sa.Column("destination", sa.Text),
        sa.Column("replaced", pg.JSONB, nullable=False, server_default=EMPTY),
        sa.Column("duplicates", pg.JSONB, nullable=False, server_default=EMPTY),
    )
    op.create_index("idx_updates_created", "updates", ["created_at"])
    op.create_table(
        "outbox",
        sa.Column("id", sa.BigInteger, primary_key=True),
        ts("created_at"),
        sa.Column("channel", sa.String(20), nullable=False),
        sa.Column("target", sa.Text, nullable=False),
        sa.Column("payload", pg.JSONB, nullable=False),
        sa.Column("status", sa.String(10), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
        ts("next_attempt_at"),
        sa.Column("last_error", sa.Text),
        sa.Column("sent_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("status IN ('pending','sent','failed')", name="ck_outbox_status"),
    )
    op.create_index("idx_outbox_due", "outbox", ["status", "next_attempt_at"])
    op.create_table(
        "carries",
        sa.Column("id", sa.BigInteger, primary_key=True),
        ts("created_at"),
        sa.Column("run_id", sa.BigInteger, sa.ForeignKey("runs.id", ondelete="SET NULL")),
        sa.Column("kavita_library_id", sa.Integer, nullable=False),
        sa.Column("kavita_series_id", sa.Integer, nullable=False),
        sa.Column("series_name", sa.Text, nullable=False),
        sa.Column("chapters_read", pg.JSONB, nullable=False, server_default=EMPTY),
        sa.Column("pages", sa.Integer, nullable=False, server_default="0"),
        sa.Column("status", sa.String(10), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
        sa.Column("done_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("status IN ('pending','done','failed')", name="ck_carries_status"),
    )


def downgrade() -> None:
    for table in ("carries", "outbox", "updates", "runs", "aliases", "users", "settings", "libraries"):
        op.drop_table(table)
