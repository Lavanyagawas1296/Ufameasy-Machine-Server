"""machine passwords in the MQTT broker's own hash format

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-14
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0010'
down_revision: Union[str, None] = '0009'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Mosquitto cannot read argon2, so each new password is also hashed the way
    # Mosquitto's password file expects. The server writes the machine accounts
    # from this column; empty for passwords issued before this revision.
    op.add_column('device_credentials', sa.Column('broker_hash', sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column('device_credentials', 'broker_hash')
