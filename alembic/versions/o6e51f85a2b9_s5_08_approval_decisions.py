"""Add approved and rejected trip states.

Revision ID: o6e51f85a2b9
Revises: n5d40e74f1a8
"""

from alembic import op


revision = "o6e51f85a2b9"
down_revision = "n5d40e74f1a8"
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
    _replace_trip_status_type(
        ("aberta", "encerrada", "aguardando_aprovacao", "aprovada", "rejeitada")
    )
    op.create_check_constraint(
        "chk_trip_status_end_date",
        "trip",
        "(status = 'aberta' AND end_date IS NULL) OR "
        "(status IN ('encerrada', 'aguardando_aprovacao', 'aprovada', "
        "'rejeitada') AND end_date IS NOT NULL)",
    )


def downgrade() -> None:
    op.drop_constraint("chk_trip_status_end_date", "trip", type_="check")
    op.execute(
        "UPDATE trip SET status = 'aguardando_aprovacao' "
        "WHERE status IN ('aprovada', 'rejeitada')"
    )
    _replace_trip_status_type(("aberta", "encerrada", "aguardando_aprovacao"))
    op.create_check_constraint(
        "chk_trip_status_end_date",
        "trip",
        "(status = 'aberta' AND end_date IS NULL) OR "
        "(status IN ('encerrada', 'aguardando_aprovacao') AND end_date IS NOT NULL)",
    )
