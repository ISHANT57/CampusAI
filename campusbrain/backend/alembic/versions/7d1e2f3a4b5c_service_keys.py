"""service_keys: per-organization, scoped machine credentials

Revision ID: 7d1e2f3a4b5c
Revises: 6c2adbe47a0e
Create Date: 2026-12-11 00:00:00.000000

M-24. Until now one global SERVICE_API_KEY gave every machine caller every
read right on one org (SERVICE_API_KEY_ORG_ID). Each row here is a key that
belongs to one org, carries explicit scopes, can be revoked on its own, and
is stored only as a hash.

Additive: a new table. The global key keeps working until it is unset, so
existing deploys are unaffected. Downgrade drops the table (and so every key
created in it).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '7d1e2f3a4b5c'
down_revision: Union[str, None] = '6c2adbe47a0e'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'service_keys',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('org_id', sa.Integer(), sa.ForeignKey('organizations.id', ondelete='CASCADE'), nullable=False),
        sa.Column('name', sa.String(length=100), nullable=False),
        sa.Column('prefix', sa.String(length=16), nullable=False),
        sa.Column('key_hash', sa.String(length=64), nullable=False),
        sa.Column('scopes', sa.String(length=200), nullable=False),
        sa.Column('created_by', sa.Integer(), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('last_used_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index('ix_service_keys_org_id', 'service_keys', ['org_id'])
    op.create_index('ix_service_keys_prefix', 'service_keys', ['prefix'], unique=True)


def downgrade() -> None:
    op.drop_index('ix_service_keys_prefix', table_name='service_keys')
    op.drop_index('ix_service_keys_org_id', table_name='service_keys')
    op.drop_table('service_keys')
