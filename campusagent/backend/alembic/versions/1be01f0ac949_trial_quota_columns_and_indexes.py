"""trial quota: runs.client_ip_hash and the indexes the quota counts use

Revision ID: 1be01f0ac949
Revises: 22a9ea4d64f6
Create Date: 2026-12-08 00:00:00.000000

M-03 / P0-3. The hosted-trial limits (per identity, per IP, global per day)
were configured but never enforced. They are now counted from the runs table
itself rather than from a separate counter table, so the count can never
drift from the runs that actually exist.

client_ip_hash is a keyed hash (identity.hash_ip), never the raw IP.

Additive only: one nullable column and three indexes. Downgrade drops them.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '1be01f0ac949'
down_revision: Union[str, None] = '22a9ea4d64f6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('runs', sa.Column('client_ip_hash', sa.String(length=64), nullable=True))
    # Per-identity count; also serves list_runs (audit 3.1: there was no
    # index on runs.identity at all).
    op.create_index('ix_runs_identity_created', 'runs', ['identity', 'created_at'])
    op.create_index('ix_runs_ip_created', 'runs', ['client_ip_hash', 'created_at'])
    op.create_index('ix_runs_mode_created', 'runs', ['mode', 'created_at'])


def downgrade() -> None:
    op.drop_index('ix_runs_mode_created', table_name='runs')
    op.drop_index('ix_runs_ip_created', table_name='runs')
    op.drop_index('ix_runs_identity_created', table_name='runs')
    op.drop_column('runs', 'client_ip_hash')
