"""customers.totp_secret: los clientes también usan Google Authenticator

Revision ID: 0008_customer_totp
Revises: 0007_task_seller_stock_check
Create Date: 2026-11-16
"""
from alembic import op
import sqlalchemy as sa

revision = "0008_customer_totp"
down_revision = "0007_task_seller_stock_check"


def upgrade() -> None:
    existing = {col["name"] for col in sa.inspect(op.get_bind()).get_columns("customers")}
    if "totp_secret" not in existing:
        op.add_column("customers", sa.Column("totp_secret", sa.String(length=32), nullable=True))


def downgrade() -> None:
    op.drop_column("customers", "totp_secret")
