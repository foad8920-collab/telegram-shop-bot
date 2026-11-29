"""widen balance money columns to Numeric(20, 10) (verified_transactions is created lazily by the bot, so its alter is guarded)

Revision ID: 44968044b2c1
Revises: 9d8e7f6a5b4c
Create Date: 2026-11-29

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '44968044b2c1'
down_revision = '9d8e7f6a5b4c'
branch_labels = None
depends_on = None


def upgrade():
    op.alter_column('users', 'balance', type_=sa.Numeric(20, 10), existing_type=sa.Numeric(12, 2), existing_nullable=False)
    op.alter_column('operations', 'operation_value', type_=sa.Numeric(20, 10), existing_type=sa.Numeric(12, 2), existing_nullable=False)
    op.alter_column('top_up_requests', 'amount_requested', type_=sa.Numeric(20, 10), existing_type=sa.Numeric(12, 2), existing_nullable=False)
    op.alter_column('top_up_requests', 'amount_received', type_=sa.Numeric(20, 10), existing_type=sa.Numeric(12, 2), existing_nullable=True)
    if 'verified_transactions' in sa.inspect(op.get_bind()).get_table_names(): op.alter_column('verified_transactions', 'amount_usd', type_=sa.Numeric(20, 10), existing_type=sa.Numeric(12, 2), existing_nullable=False)


def downgrade():
    if 'verified_transactions' in sa.inspect(op.get_bind()).get_table_names(): op.alter_column('verified_transactions', 'amount_usd', type_=sa.Numeric(12, 2), existing_type=sa.Numeric(20, 10), existing_nullable=False)
    op.alter_column('top_up_requests', 'amount_received', type_=sa.Numeric(12, 2), existing_type=sa.Numeric(20, 10), existing_nullable=True)
    op.alter_column('top_up_requests', 'amount_requested', type_=sa.Numeric(12, 2), existing_type=sa.Numeric(20, 10), existing_nullable=False)
    op.alter_column('operations', 'operation_value', type_=sa.Numeric(12, 2), existing_type=sa.Numeric(20, 10), existing_nullable=False)
    op.alter_column('users', 'balance', type_=sa.Numeric(12, 2), existing_type=sa.Numeric(20, 10), existing_nullable=False)