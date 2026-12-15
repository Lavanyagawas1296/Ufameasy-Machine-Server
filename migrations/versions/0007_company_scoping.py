"""machines shared between companies, and company ownership of job files

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-14
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0007'
down_revision: Union[str, None] = '0006'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # devices.company_id stays the owner; a share lets another company see the
    # same machine as well.
    op.create_table(
        'device_shares',
        sa.Column('device_id', sa.Text(), sa.ForeignKey('devices.device_id'), primary_key=True),
        sa.Column('company_id', sa.Integer(), sa.ForeignKey('companies.company_id'), primary_key=True),
        sa.Column('created_at', sa.Text(), nullable=False),
    )

    # Uploaded job files belong to the uploader's company. NULL = uploaded by
    # staff, visible to staff only. The same file may exist once per company,
    # so one company's upload never reveals that another already has it.
    op.add_column('rmc_server_files', sa.Column(
        'company_id', sa.Integer(), sa.ForeignKey('companies.company_id'), nullable=True))
    op.execute(
        "UPDATE rmc_server_files SET company_id = ("
        " SELECT u.company_id FROM users u WHERE u.username = rmc_server_files.uploaded_by)"
    )
    op.execute("ALTER TABLE rmc_server_files DROP CONSTRAINT IF EXISTS rmc_server_files_sha256_key")
    op.create_index('uq_rmc_server_files_sha_company', 'rmc_server_files',
                    ['sha256', sa.text('COALESCE(company_id, 0)')], unique=True)

    # gcode_files keeps one row per content hash, with the first machine that
    # sent it. Any further machine that uses the same file is recorded here.
    op.create_table(
        'gcode_file_devices',
        sa.Column('sha256', sa.Text(), primary_key=True),
        sa.Column('device_id', sa.Text(), primary_key=True),
        sa.Column('file_name', sa.Text(), nullable=False),
        sa.Column('last_seen', sa.Text(), nullable=False),
    )
    # Files already sent to a machine from the dashboard stay in its history.
    op.execute("""
        INSERT INTO gcode_file_devices (sha256, device_id, file_name, last_seen)
        SELECT f.sha256, c.device_id, MAX(f.display_name), MAX(c.issued_at)
          FROM rmc_commands c
          JOIN rmc_server_files f ON f.file_id = c.params_json::json ->> 'file_id'
         WHERE c.action = 'load'
         GROUP BY f.sha256, c.device_id
    """)


def downgrade() -> None:
    op.drop_table('gcode_file_devices')
    op.drop_index('uq_rmc_server_files_sha_company', table_name='rmc_server_files')
    # Fails if two companies hold the same file: remove one copy first.
    op.create_unique_constraint('rmc_server_files_sha256_key', 'rmc_server_files', ['sha256'])
    op.drop_column('rmc_server_files', 'company_id')
    op.drop_table('device_shares')
