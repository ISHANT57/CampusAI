"""runs: idempotency_key (M-35)

Revision ID: c6d2a8f1e3b7
Revises: a3f9c2e1d4b6
Create Date: 2026-12-11 00:00:00.000000

The Idempotency-Key a client sent with POST /runs, unique per tenant and
identity, so a retried or double-sent request returns the run the first one
created instead of starting a second. Additive and nullable; NULLs never
collide in a unique index, so runs created without a key are unaffected.
Downgrade drops the index and the column.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c6d2a8f1e3b7'
down_revision: Union[str, None] = 'a3f9c2e1d4b6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('runs', sa.Column('idempotency_key', sa.String(length=128), nullable=True))
    op.create_index('uq_runs_idempotency', 'runs', ['tenant_id', 'identity', 'idempotency_key'], unique=True)


def downgrade() -> None:
    op.drop_index('uq_runs_idempotency', table_name='runs')
    op.drop_column('runs', 'idempotency_key')
