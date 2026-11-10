"""Send closed trips to approval.

Revision ID: n5d40e74f1a8
Revises: m4c29d63e0f7
"""

from alembic import op


revision = "n5d40e74f1a8"
down_revision = "m4c29d63e0f7"
branch_labels = None
depends_on = None


def _replace_trip_status_type(values: tuple[str, ...]) -> None:
    enum_values = ", ".join(f"'{value}'" for value in values)
    op.execute("ALTER TABLE trip ALTER COLUMN status DROP DEFAULT")
    op.execute(
        "ALTER TABLE trip ALTER COLUMN status TYPE VARCHAR(30) USING status::text"
    )
    op.execute("DROP TYPE trip_status")
    op.execute(f"CREATE TYPE trip_status AS ENUM ({enum_values})")
    op.execute(
        "ALTER TABLE trip ALTER COLUMN status TYPE trip_status "
        "USING status::trip_status"
    )
    op.execute("ALTER TABLE trip ALTER COLUMN status SET DEFAULT 'aberta'::trip_status")


def upgrade() -> None:
    op.drop_constraint("chk_trip_status_end_date", "trip", type_="check")
    _replace_trip_status_type(("aberta", "encerrada", "aguardando_aprovacao"))
    op.execute(
        "UPDATE trip SET status = 'aguardando_aprovacao' WHERE status = 'encerrada'"
    )
    op.create_check_constraint(
        "chk_trip_status_end_date",
        "trip",
        "(status = 'aberta' AND end_date IS NULL) OR "
        "(status IN ('encerrada', 'aguardando_aprovacao') AND end_date IS NOT NULL)",
    )


def downgrade() -> None:
    op.drop_constraint("chk_trip_status_end_date", "trip", type_="check")
    op.execute(
        "UPDATE trip SET status = 'encerrada' WHERE status = 'aguardando_aprovacao'"
    )
    _replace_trip_status_type(("aberta", "encerrada"))
    op.create_check_constraint(
        "chk_trip_status_end_date",
        "trip",
        "(status = 'aberta' AND end_date IS NULL) OR "
        "(status = 'encerrada' AND end_date IS NOT NULL)",
    )
