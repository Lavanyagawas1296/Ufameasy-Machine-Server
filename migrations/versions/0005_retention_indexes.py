"""indexes for the telemetry retention purge

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-11
"""
from typing import Sequence, Union

from alembic import op


revision: str = '0005'
down_revision: Union[str, None] = '0004'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # db.purge_old_telemetry deletes by date; without these it scans the
    # whole table once a day.
    op.create_index('idx_runtime_log_recorded_at', 'runtime_log', ['recorded_at'])
    op.create_index('idx_slice_data_recorded_at', 'slice_data', ['recorded_at'])


def downgrade() -> None:
    op.drop_index('idx_slice_data_recorded_at', table_name='slice_data')
    op.drop_index('idx_runtime_log_recorded_at', table_name='runtime_log')
