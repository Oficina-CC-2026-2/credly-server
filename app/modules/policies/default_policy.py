import uuid
from datetime import date
from decimal import Decimal
from typing import Sequence
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.postgres.models import ExpenseCategory, PolicyRule, PolicyRuleType, ReimbursementPolicy
from app.domain.clock import today_sao_paulo

STANDARD_CATEGORIES: tuple[str, ...] = (
    "Hospedagem",
    "Alimentação",
    "Transporte",
    "Combustível",
    "Outros",
)

DEFAULT_RULES_SPEC: tuple[tuple[str, PolicyRuleType, Decimal], ...] = (
    # Alimentação
    ("Alimentação", PolicyRuleType.limite_por_dia, Decimal("100.00")),
    ("Alimentação", PolicyRuleType.comprovante_obrigatorio, Decimal("30.00")),
    # Hospedagem
    ("Hospedagem", PolicyRuleType.limite_por_despesa, Decimal("350.00")),
    ("Hospedagem", PolicyRuleType.comprovante_obrigatorio, Decimal("0.01")),
    # Transporte
    ("Transporte", PolicyRuleType.limite_por_despesa, Decimal("150.00")),
    ("Transporte", PolicyRuleType.comprovante_obrigatorio, Decimal("30.00")),
    # Combustível
    ("Combustível", PolicyRuleType.comprovante_obrigatorio, Decimal("50.00")),
    # Outros
    ("Outros", PolicyRuleType.teto_por_viagem, Decimal("2000.00")),
)


def get_default_category_id(tenant_id: UUID, category_name: str) -> UUID:
    """Retorna um UUIDv5 determinístico para a categoria padrão de um tenant."""
    return uuid.uuid5(tenant_id, category_name)


async def seed_default_categories(
    session: AsyncSession,
    tenant_id: UUID,
    category_ids: dict[str, UUID] | None = None,
) -> dict[str, UUID]:
    """Persist the five standard tenant categories without creating duplicates."""
    resolved = dict(category_ids or {})
    for category_name in STANDARD_CATEGORIES:
        if category_name in resolved:
            continue
        category_id = get_default_category_id(tenant_id, category_name)
        category = await session.get(ExpenseCategory, category_id)
        if category is None:
            session.add(ExpenseCategory(
                id=category_id,
                tenant_id=tenant_id,
                name=category_name,
                active=True,
            ))
        resolved[category_name] = category_id
    await session.flush()
    return resolved


async def seed_default_policy(
    session: AsyncSession,
    tenant_id: UUID,
    tenant_name: str | None = None,
    category_ids: dict[str, UUID] | None = None,
    vigente_desde: date | None = None,
) -> ReimbursementPolicy:
    """Cria a política modelo ativa para o tenant recém-criado/onboarded com regras padrão.
    
    A operação é idempotente: caso o tenant já possua uma política ativa cadastrada,
    a mesma é retornada sem duplicar registros ou violar a constraint única.
    """
    resolved_category_ids = await seed_default_categories(
        session, tenant_id, category_ids
    )

    existing = await session.scalar(
        select(ReimbursementPolicy).where(
            ReimbursementPolicy.tenant_id == tenant_id,
            ReimbursementPolicy.ativa.is_(True),
        )
    )
    if existing is not None:
        return existing

    policy_name = f"Política Padrão - {tenant_name}" if tenant_name else "Política Padrão"
    effective_date = vigente_desde or today_sao_paulo()

    policy = ReimbursementPolicy(
        tenant_id=tenant_id,
        nome=policy_name,
        versao=1,
        vigente_desde=effective_date,
        ativa=True,
    )
    session.add(policy)
    await session.flush()

    for cat_name, rule_type, value in DEFAULT_RULES_SPEC:
        cat_id = resolved_category_ids[cat_name]

        rule = PolicyRule(
            policy_id=policy.id,
            category_id=cat_id,
            tipo=rule_type,
            valor=value,
            unidade="BRL",
        )
        session.add(rule)

    await session.flush()
    return policy
