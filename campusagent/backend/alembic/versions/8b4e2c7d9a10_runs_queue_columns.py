"""runs: attempts + lease_owner, and a queue index (M-18)

Revision ID: 8b4e2c7d9a10
Revises: 5d3c8a1f0b27
Create Date: 2026-12-09 00:00:00.000000

Durable run queue. A run with status `created` is a queue entry; a worker
claims one with SELECT ... FOR UPDATE SKIP LOCKED and records itself in
lease_owner. `attempts` counts claims, so a run that keeps getting
interrupted is failed after a bound instead of retried forever.

Additive only: two columns (attempts defaults to 0 for existing rows,
lease_owner is nullable) and one index. Downgrade drops them.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '8b4e2c7d9a10'
down_revision: Union[str, None] = '5d3c8a1f0b27'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('runs', sa.Column('attempts', sa.Integer(), nullable=False, server_default='0'))
    op.add_column('runs', sa.Column('lease_owner', sa.String(length=64), nullable=True))
    # The claim query: oldest queued run first.
    op.create_index('ix_runs_status_created', 'runs', ['status', 'created_at'])


def downgrade() -> None:
    op.drop_index('ix_runs_status_created', table_name='runs')
    op.drop_column('runs', 'lease_owner')
    op.drop_column('runs', 'attempts')
