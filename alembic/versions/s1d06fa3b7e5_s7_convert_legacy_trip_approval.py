"""Convert legacy trips (encerrada + approval_status) to the real approval model.

Revision ID: s1d06fa3b7e5
Revises: r0c95e29f7b3

Before S5-07/S5-08 a closed trip was `status = 'encerrada'` plus a separate
`approval_status` (pendente / aprovada / rejeitada) with `closed_at` and
`approved_at`. The real flow (S5-07/S5-08/S5-14) uses `trip.status`
(`aguardando_aprovacao` | `aprovada` | `rejeitada`) with `submitted_at` and
`decided_at`. Rows still in the legacy shape never reach the approval queue and
were only seen by an analytics compatibility branch, which is now removed.

Conversion (only rows with `status = 'encerrada'`):
- approval_status pendente / aguardando_aprovacao -> status aguardando_aprovacao,
  submitted_at = closed_at;
- approval_status aprovada -> status aprovada, submitted_at = closed_at,
  decided_at = approved_at;
- approval_status rejeitada -> status rejeitada, submitted_at = closed_at,
  decided_at = approved_at (the legacy decision instant, when there is one).
`COALESCE` keeps any value the real flow already wrote. `rejection_reason` and
`decided_by_user_id` stay NULL: the legacy rows never stored them.

Idempotent: a converted row no longer has `status = 'encerrada'`, so running the
statements again changes nothing. `approval_status`, `closed_at` and
`approved_at` are kept (the flow still mirrors them); only the pending rows get
`approval_status = 'aguardando_aprovacao'`, as `close_trip` writes it.

RLS: `trip` has FORCE ROW LEVEL SECURITY keyed on `app.current_tenant`, so a
plain UPDATE only works when the migration role is a superuser or has
BYPASSRLS (the earlier data migrations, e.g. n5d40e74f1a8, rely on that). This
one does not: it sets `app.current_tenant` (transaction-local) for each tenant
and updates that tenant's rows through the normal policy. `tenant` itself has no
RLS. The setting is cleared at the end so later migrations in the same
transaction do not inherit it.

Downgrade does nothing: converted rows cannot be told apart from rows the real
flow created, and the legacy columns still hold the equivalent state.
"""
from alembic import op
import sqlalchemy as sa


revision = "s1d06fa3b7e5"
down_revision = "r0c95e29f7b3"
branch_labels = None
depends_on = None


_TO_PENDING = sa.text("""
    UPDATE trip
    SET status = 'aguardando_aprovacao',
        approval_status = 'aguardando_aprovacao',
        submitted_at = COALESCE(submitted_at, closed_at)
    WHERE tenant_id = CAST(:tenant_id AS uuid)
      AND status = 'encerrada'
      AND approval_status IN ('pendente', 'aguardando_aprovacao')
""")

_TO_DECIDED = sa.text("""
    UPDATE trip
    SET status = CAST(:decision AS trip_status),
        submitted_at = COALESCE(submitted_at, closed_at),
        decided_at = COALESCE(decided_at, approved_at)
    WHERE tenant_id = CAST(:tenant_id AS uuid)
      AND status = 'encerrada'
      AND approval_status = :decision
""")


def upgrade() -> None:
    bind = op.get_bind()
    tenant_ids = [str(t) for t in bind.execute(sa.text("SELECT id FROM tenant")).scalars()]
    for tenant_id in tenant_ids:
        bind.execute(
            sa.text("SELECT set_config('app.current_tenant', :tenant_id, true)"),
            {"tenant_id": tenant_id},
        )
        bind.execute(_TO_PENDING, {"tenant_id": tenant_id})
        for decision in ("aprovada", "rejeitada"):
            bind.execute(_TO_DECIDED, {"tenant_id": tenant_id, "decision": decision})
    bind.execute(sa.text("SELECT set_config('app.current_tenant', '', true)"))


def downgrade() -> None:
    # Data conversion is not reverted; see the module docstring.
    pass
