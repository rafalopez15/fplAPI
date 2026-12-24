# Alembic requires names like revision, and file names start with the revision id.
# Migrations repeat the same column definitions, which isn't duplicated logic.
# pylint: disable=invalid-name,duplicate-code
"""add team totals points

Revision ID: c3d51f8e6a24
Revises: 82a207c5af7f
Create Date: 2026-12-23 22:30:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "c3d51f8e6a24"
down_revision: Union[str, Sequence[str], None] = "82a207c5af7f"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # NOT NULL without a default: nothing has written to the table yet.
    op.add_column("team_totals", sa.Column("points", sa.Integer(), nullable=False))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("team_totals", "points")
