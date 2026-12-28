# Alembic requires names like revision, and file names start with the revision id.
# Migrations repeat the same column definitions, which isn't duplicated logic.
# pylint: disable=invalid-name,duplicate-code
"""add team totals transfers

Revision ID: d4e8a1c97b35
Revises: c3d51f8e6a24
Create Date: 2026-12-27 21:30:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "d4e8a1c97b35"
down_revision: Union[str, Sequence[str], None] = "c3d51f8e6a24"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("team_totals", sa.Column("transfers", sa.Integer(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("team_totals", "transfers")
