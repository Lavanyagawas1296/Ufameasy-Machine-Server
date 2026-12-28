"""user limit and suspend switch per company; super admin lock per user

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-21

Safe on every database state: it checks what exists first.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0013'
down_revision: Union[str, None] = '0012'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _columns(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    companies = _columns("companies")
    if "max_users" not in companies:
        op.add_column('companies', sa.Column('max_users', sa.Integer(), nullable=False,
                                             server_default=sa.text('10')))
    if "is_active" not in companies:
        op.add_column('companies', sa.Column('is_active', sa.Integer(), nullable=False,
                                             server_default=sa.text('1')))
    if "locked_by_admin" not in _columns("users"):
        op.add_column('users', sa.Column('locked_by_admin', sa.Integer(), nullable=False,
                                         server_default=sa.text('0')))


def downgrade() -> None:
    if "locked_by_admin" in _columns("users"):
        op.drop_column('users', 'locked_by_admin')
    companies = _columns("companies")
    for name in ("is_active", "max_users"):
        if name in companies:
            op.drop_column('companies', name)
