"""runs: prompt_version (M-29)

Revision ID: a3f9c2e1d4b6
Revises: 8b4e2c7d9a10
Create Date: 2026-12-11 00:00:00.000000

Which prompt template a run was given: agent/<n>+<fingerprint of the fixed
wording> (agent/prompts.PROMPT_VERSION). Additive and nullable: runs from
before M-29 have none. Downgrade drops it.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a3f9c2e1d4b6'
down_revision: Union[str, None] = '8b4e2c7d9a10'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('runs', sa.Column('prompt_version', sa.String(length=64), nullable=True))


def downgrade() -> None:
    op.drop_column('runs', 'prompt_version')
