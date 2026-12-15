"""which organisation uses the PGP dashboard (customer_ui), chosen on /admin

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-14

Replaced by the per-organisation choice in 0012, which also removes this
column. Kept as first released, because databases have already run it.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0011'
down_revision: Union[str, None] = '0010'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _columns() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns("companies")}


def upgrade() -> None:
    if "own_dashboard" not in _columns():
        op.add_column('companies', sa.Column('own_dashboard', sa.Integer(), nullable=False,
                                             server_default=sa.text('0')))


def downgrade() -> None:
    if "own_dashboard" in _columns():
        op.drop_column('companies', 'own_dashboard')
