"""per-machine credentials, and a machine lifecycle status

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-12
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0006'
down_revision: Union[str, None] = '0005'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # provisioned: registered, never reported. active: has reported.
    # suspended: registered but refused (decommissioned, or unpaid).
    op.add_column('devices', sa.Column('status', sa.Text(), nullable=True))
    op.add_column('devices', sa.Column('created_at', sa.Text(), nullable=True))
    op.add_column('devices', sa.Column('first_seen', sa.Text(), nullable=True))
    # Machines already in the table have reported if they have a last_seen.
    op.execute(
        "UPDATE devices SET status = CASE WHEN last_seen IS NULL"
        " THEN 'provisioned' ELSE 'active' END WHERE status IS NULL"
    )
    op.execute("UPDATE devices SET first_seen = last_seen WHERE first_seen IS NULL")

    # One row per issued credential. Several live rows per device are allowed,
    # which is what lets a password be rotated without downtime: issue the new
    # one, move the machine over, then revoke the old one.
    op.create_table(
        'device_credentials',
        sa.Column('credential_id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column('device_id', sa.Text(), sa.ForeignKey('devices.device_id'), nullable=False),
        # argon2 hash; the password itself is never stored.
        sa.Column('password_hash', sa.Text(), nullable=False),
        sa.Column('created_at', sa.Text(), nullable=False),
        sa.Column('created_by', sa.Integer(), sa.ForeignKey('users.user_id'), nullable=True),
        sa.Column('expires_at', sa.Text(), nullable=True),
        sa.Column('revoked_at', sa.Text(), nullable=True),
        sa.Column('last_used_at', sa.Text(), nullable=True),
    )
    op.create_index('idx_device_credentials_device', 'device_credentials', ['device_id'])


def downgrade() -> None:
    op.drop_index('idx_device_credentials_device', table_name='device_credentials')
    op.drop_table('device_credentials')
    op.drop_column('devices', 'first_seen')
    op.drop_column('devices', 'created_at')
    op.drop_column('devices', 'status')
