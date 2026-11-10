"""Enforce tenant consistency across the Sprint 4 business model.

Revision ID: l3b18c52d9e6
Revises: k2a07f41c8d5
"""

from alembic import op
import sqlalchemy as sa


revision = "l3b18c52d9e6"
down_revision = "k2a07f41c8d5"
branch_labels = None
depends_on = None


def _reject_inconsistent_existing_data() -> None:
    """Fail visibly instead of legitimizing a pre-existing cross-tenant link."""
    op.execute(
        """
        DO $$
        BEGIN
          IF EXISTS (
            SELECT 1 FROM trip t LEFT JOIN "user" u ON u.id = t.user_id
            WHERE u.id IS NULL OR u.tenant_id IS DISTINCT FROM t.tenant_id
          ) THEN
            RAISE EXCEPTION 'trip contains a user from another tenant';
          END IF;
          IF EXISTS (
            SELECT 1 FROM expense e LEFT JOIN trip t ON t.id = e.trip_id
            WHERE t.id IS NULL OR t.tenant_id IS DISTINCT FROM e.tenant_id
          ) THEN
            RAISE EXCEPTION 'expense contains a trip from another tenant';
          END IF;
          IF EXISTS (
            SELECT 1 FROM expense e LEFT JOIN expense_category c ON c.id = e.category_id
            WHERE c.id IS NULL OR c.tenant_id IS DISTINCT FROM e.tenant_id
          ) THEN
            RAISE EXCEPTION 'expense contains a category from another tenant';
          END IF;
          IF EXISTS (
            SELECT 1 FROM receipt r LEFT JOIN expense e ON e.id = r.expense_id
            WHERE e.id IS NULL OR e.tenant_id IS DISTINCT FROM r.tenant_id
          ) THEN
            RAISE EXCEPTION 'receipt contains an expense from another tenant';
          END IF;
          IF EXISTS (
            SELECT 1 FROM trip
            WHERE (status = 'aberta' AND end_date IS NOT NULL)
               OR (status = 'encerrada' AND end_date IS NULL)
          ) THEN
            RAISE EXCEPTION 'trip status and end_date are inconsistent';
          END IF;
          IF EXISTS (
            SELECT 1 FROM receipt
            WHERE object_key NOT LIKE tenant_id::text || '/receipts/%'
          ) THEN
            RAISE EXCEPTION 'receipt object_key does not belong to its tenant';
          END IF;
        END $$;
        """
    )


def upgrade() -> None:
    _reject_inconsistent_existing_data()

    op.create_unique_constraint("uq_user_tenant_id_id", "user", ["tenant_id", "id"])
    op.create_unique_constraint(
        "uq_expense_category_tenant_id_id", "expense_category", ["tenant_id", "id"]
    )
    op.create_unique_constraint("uq_trip_tenant_id_id", "trip", ["tenant_id", "id"])
    op.create_unique_constraint("uq_expense_tenant_id_id", "expense", ["tenant_id", "id"])

    op.drop_constraint("trip_user_id_fkey", "trip", type_="foreignkey")
    op.drop_constraint("expense_trip_id_fkey", "expense", type_="foreignkey")
    op.drop_constraint("expense_category_id_fkey", "expense", type_="foreignkey")
    op.drop_constraint("receipt_expense_id_fkey", "receipt", type_="foreignkey")

    op.create_foreign_key(
        "fk_trip_tenant_user",
        "trip",
        "user",
        ["tenant_id", "user_id"],
        ["tenant_id", "id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_expense_tenant_trip",
        "expense",
        "trip",
        ["tenant_id", "trip_id"],
        ["tenant_id", "id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_expense_tenant_category",
        "expense",
        "expense_category",
        ["tenant_id", "category_id"],
        ["tenant_id", "id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_receipt_tenant_expense",
        "receipt",
        "expense",
        ["tenant_id", "expense_id"],
        ["tenant_id", "id"],
        ondelete="CASCADE",
    )

    op.create_check_constraint(
        "chk_trip_status_end_date",
        "trip",
        "(status = 'aberta' AND end_date IS NULL) OR "
        "(status = 'encerrada' AND end_date IS NOT NULL)",
    )
    op.create_unique_constraint(
        "uq_receipt_tenant_object_key", "receipt", ["tenant_id", "object_key"]
    )
    op.create_check_constraint(
        "chk_receipt_object_key_tenant_prefix",
        "receipt",
        "object_key LIKE CAST(tenant_id AS VARCHAR) || '/receipts/%'",
    )


def downgrade() -> None:
    op.drop_constraint(
        "chk_receipt_object_key_tenant_prefix", "receipt", type_="check"
    )
    op.drop_constraint("uq_receipt_tenant_object_key", "receipt", type_="unique")
    op.drop_constraint("chk_trip_status_end_date", "trip", type_="check")

    op.drop_constraint("fk_receipt_tenant_expense", "receipt", type_="foreignkey")
    op.drop_constraint("fk_expense_tenant_category", "expense", type_="foreignkey")
    op.drop_constraint("fk_expense_tenant_trip", "expense", type_="foreignkey")
    op.drop_constraint("fk_trip_tenant_user", "trip", type_="foreignkey")

    op.create_foreign_key(
        "trip_user_id_fkey", "trip", "user", ["user_id"], ["id"], ondelete="RESTRICT"
    )
    op.create_foreign_key(
        "expense_trip_id_fkey",
        "expense",
        "trip",
        ["trip_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "expense_category_id_fkey",
        "expense",
        "expense_category",
        ["category_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "receipt_expense_id_fkey",
        "receipt",
        "expense",
        ["expense_id"],
        ["id"],
        ondelete="CASCADE",
    )

    op.drop_constraint("uq_expense_tenant_id_id", "expense", type_="unique")
    op.drop_constraint("uq_trip_tenant_id_id", "trip", type_="unique")
    op.drop_constraint(
        "uq_expense_category_tenant_id_id", "expense_category", type_="unique"
    )
    op.drop_constraint("uq_user_tenant_id_id", "user", type_="unique")
