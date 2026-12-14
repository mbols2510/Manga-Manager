"""intake folder for novel / fanfic libraries

Revision ID: 0003
Revises: 0002
"""
from alembic import op
import sqlalchemy as sa

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # where another app drops epubs (novel) or AO3 HTML downloads (fanfic); NULL for manga libraries
    op.add_column("libraries", sa.Column("intake_path", sa.Text))


def downgrade() -> None:
    op.drop_column("libraries", "intake_path")
