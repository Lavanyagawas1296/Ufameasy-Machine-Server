"""which organisation uses the PGP dashboard (customer_ui), chosen on /admin

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-14
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0011'
down_revision: Union[str, None] = '0010'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1 for at most one organisation. While none is chosen, the organisation
    # named in UFAM_DASHBOARD_COMPANY keeps it, as before.
    op.add_column('companies', sa.Column('own_dashboard', sa.Integer(), nullable=False,
                                         server_default=sa.text('0')))


def downgrade() -> None:
    op.drop_column('companies', 'own_dashboard')
