"""organisation self-service: per-user machine access, org-disabled machines

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-14
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0009'
down_revision: Union[str, None] = '0008'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Existing users keep seeing every machine of their organisation.
    op.add_column('users', sa.Column('all_devices', sa.Integer(), nullable=False,
                                     server_default=sa.text('1')))
    op.create_table(
        'user_devices',
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.user_id', ondelete='CASCADE'),
                  primary_key=True),
        sa.Column('device_id', sa.Text(), sa.ForeignKey('devices.device_id'), primary_key=True),
    )
    op.add_column('devices', sa.Column('company_disabled', sa.Integer(), nullable=False,
                                       server_default=sa.text('0')))


def downgrade() -> None:
    op.drop_column('devices', 'company_disabled')
    op.drop_table('user_devices')
    op.drop_column('users', 'all_devices')
