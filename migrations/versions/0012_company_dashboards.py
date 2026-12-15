"""which dashboards each organisation gets: main, customer (PGP) or both

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-14

Safe on every database state: it checks what exists first, so it also
repairs a database where the column was added by hand.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0012'
down_revision: Union[str, None] = '0011'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _columns() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns("companies")}


def upgrade() -> None:
    # 'main', 'customer' or 'both', chosen by the provider on /admin. Empty
    # until chosen: then the organisation named in UFAM_DASHBOARD_COMPANY gets
    # both and every other organisation the main dashboard.
    if "dashboards" not in _columns():
        op.add_column('companies', sa.Column('dashboards', sa.Text(), nullable=True))
    if "own_dashboard" in _columns():
        # The organisation that had the PGP dashboard keeps it, with the main one.
        op.execute("UPDATE companies SET dashboards = 'both' WHERE own_dashboard = 1 AND dashboards IS NULL")
        op.drop_column('companies', 'own_dashboard')


def downgrade() -> None:
    if "dashboards" in _columns():
        op.drop_column('companies', 'dashboards')
