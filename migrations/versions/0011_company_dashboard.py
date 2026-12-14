"""which dashboards each organisation gets: main, customer (PGP) or both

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
    # 'main', 'customer' or 'both', chosen by the provider on /admin. Empty
    # until chosen: then the organisation named in UFAM_DASHBOARD_COMPANY gets
    # both and every other organisation the main dashboard, as before.
    op.add_column('companies', sa.Column('dashboards', sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column('companies', 'dashboards')
