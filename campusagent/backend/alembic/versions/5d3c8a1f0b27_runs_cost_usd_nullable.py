"""runs.cost_usd: nullable, NULL meaning "price unknown"

Revision ID: 5d3c8a1f0b27
Revises: 1be01f0ac949
Create Date: 2026-12-08 00:00:00.000000

M-17 / P1-15. cost_usd was NOT NULL DEFAULT 0 and never written, so every run
claimed to have cost $0.00. It is now computed when a run finishes from the
model's price and its token counts -- and when the price is unknown it is
NULL, because 0 would assert "free".

Non-destructive: relaxes a constraint and drops a server default. Existing
rows keep their 0, which for them is equally "never computed"; they are NOT
rewritten to NULL here (no data migration). Downgrade restores NOT NULL after
setting any NULL to 0.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '5d3c8a1f0b27'
down_revision: Union[str, None] = '1be01f0ac949'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column('runs', 'cost_usd', existing_type=sa.Numeric(10, 6),
                    nullable=True, server_default=None)


def downgrade() -> None:
    op.execute("UPDATE runs SET cost_usd = 0 WHERE cost_usd IS NULL")
    op.alter_column('runs', 'cost_usd', existing_type=sa.Numeric(10, 6), nullable=False)
