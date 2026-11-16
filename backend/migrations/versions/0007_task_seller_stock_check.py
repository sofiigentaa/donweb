"""tasks.seller_id y CHECK de stock no negativo

Revision ID: 0007_task_seller_stock_check
Revises: 0006_seller_admin
Create Date: 2026-11-16
"""
from alembic import op
import sqlalchemy as sa

revision = "0007_task_seller_stock_check"
down_revision = "0006_seller_admin"


def _columns(table: str) -> set[str]:
    return {col["name"] for col in sa.inspect(op.get_bind()).get_columns(table)}


def _checks(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_check_constraints(table)}


def upgrade() -> None:
    bind = op.get_bind()

    # 1) Tareas asociadas al vendedor por ID (no por prefijo del título)
    if "seller_id" not in _columns("tasks"):
        op.add_column("tasks", sa.Column("seller_id", sa.Integer(), nullable=True))
        op.create_foreign_key("fk_tasks_seller_id", "tasks", "sellers", ["seller_id"], ["id"])
        op.create_index("ix_tasks_seller_id", "tasks", ["seller_id"])
    # Completar las tareas existentes cuando el nombre del título identifica a un único vendedor.
    bind.execute(sa.text("""
        UPDATE tasks t SET seller_id = s.id
        FROM sellers s
        WHERE t.seller_id IS NULL
          AND t.assistant = 'vendedores'
          AND split_part(t.title, ': ', 1) = s.name
          AND (SELECT count(*) FROM sellers s2 WHERE s2.name = s.name) = 1
    """))

    # 2) El stock nunca puede quedar negativo
    bind.execute(sa.text("UPDATE products SET stock_quantity = 0 WHERE stock_quantity < 0"))
    bind.execute(sa.text("UPDATE products SET reserved_quantity = 0 WHERE reserved_quantity < 0"))
    existing = _checks("products")
    if "ck_products_stock_nonneg" not in existing:
        op.create_check_constraint("ck_products_stock_nonneg", "products", "stock_quantity >= 0")
    if "ck_products_reserved_nonneg" not in existing:
        op.create_check_constraint("ck_products_reserved_nonneg", "products", "reserved_quantity >= 0")


def downgrade() -> None:
    op.drop_constraint("ck_products_reserved_nonneg", "products", type_="check")
    op.drop_constraint("ck_products_stock_nonneg", "products", type_="check")
    inspector = sa.inspect(op.get_bind())
    # El nombre de la clave foránea depende de si la creó esta migración o create_all (0001).
    for fk in inspector.get_foreign_keys("tasks"):
        if fk["constrained_columns"] == ["seller_id"]:
            op.drop_constraint(fk["name"], "tasks", type_="foreignkey")
    if any(ix["name"] == "ix_tasks_seller_id" for ix in inspector.get_indexes("tasks")):
        op.drop_index("ix_tasks_seller_id", table_name="tasks")
    op.drop_column("tasks", "seller_id")
