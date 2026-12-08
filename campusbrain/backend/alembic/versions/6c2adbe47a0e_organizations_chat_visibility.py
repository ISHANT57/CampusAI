"""organizations.chat_visibility

Revision ID: 6c2adbe47a0e
Revises: f3a1b2c4d5e6
Create Date: 2026-12-08 00:00:00.000000

M-06 / P0-6. Before this, every org's corpus was answerable by any anonymous
caller who could name its slug. There was no way to make a knowledge base
private.

  public         anyone may chat with this org's corpus (the old behaviour)
  authenticated  only signed-in users OF THIS ORG may chat with it

Existing rows are backfilled to 'public', so the live chatbot keeps working
exactly as before. The server default is then switched to 'authenticated', so
any org created afterwards is private unless someone deliberately opens it.
Private by default, public by decision.

Non-destructive: adding a column with a constant default does not rewrite the
table on Postgres 11+. Downgrade drops only the new column.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '6c2adbe47a0e'
down_revision: Union[str, None] = 'f3a1b2c4d5e6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'organizations',
        sa.Column('chat_visibility', sa.String(length=16), nullable=False, server_default='public'),
    )
    op.create_check_constraint(
        'ck_organizations_chat_visibility',
        'organizations',
        "chat_visibility IN ('public', 'authenticated')",
    )
    op.alter_column('organizations', 'chat_visibility', server_default='authenticated')


def downgrade() -> None:
    op.drop_constraint('ck_organizations_chat_visibility', 'organizations', type_='check')
    op.drop_column('organizations', 'chat_visibility')
