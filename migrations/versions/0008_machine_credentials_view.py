"""read-only view the MQTT broker uses to check machine passwords

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-14
"""
from typing import Sequence, Union

from alembic import op


revision: str = '0008'
down_revision: Union[str, None] = '0007'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # One row per machine: its newest credential that is neither revoked nor
    # expired. "enabled" is false for a suspended machine. The broker gets
    # SELECT on this view only (docs/DEPLOY_VPS.md), never on the tables.
    op.execute("""
        CREATE VIEW machine_credentials AS
        SELECT DISTINCT ON (c.device_id)
               c.device_id,
               c.password_hash,
               COALESCE(d.status, 'provisioned') <> 'suspended' AS enabled,
               d.created_at,
               c.created_at AS rotated_at
          FROM device_credentials c
          JOIN devices d ON d.device_id = c.device_id
         WHERE c.revoked_at IS NULL
           AND (c.expires_at IS NULL OR c.expires_at::timestamptz > now())
         ORDER BY c.device_id, c.credential_id DESC
    """)


def downgrade() -> None:
    op.execute("DROP VIEW machine_credentials")
