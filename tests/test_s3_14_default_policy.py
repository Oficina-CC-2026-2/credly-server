import asyncio
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.application.invitations import hash_invitation_token
from app.db.policy_repository import PolicyRepository
from app.db.postgres.models import (
    Base,
    Invitation,
    InvitationStatus,
    PolicyRule,
    PolicyRuleType,
    ReimbursementPolicy,
    Tenant,
)
from app.infrastructure.invitations import SqlAlchemyInvitationRepository
from app.modules.policies.default_policy import (
    DEFAULT_RULES_SPEC,
    STANDARD_CATEGORIES,
    get_default_category_id,
    seed_default_policy,
)
from app.modules.policies.engine import EvaluationStatus, ExpenseInput
from app.domain.clock import today_sao_paulo
from app.modules.policies.service import PolicyVersionService


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_seed_default_policy_creates_active_policy_with_rules():
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)

        tenant_id = uuid4()
        async with sessions() as session:
            tenant = Tenant(id=tenant_id, name="Acme Corp", cnpj="12345678000199")
            session.add(tenant)
            await session.commit()

            policy = await seed_default_policy(session, tenant_id, tenant_name="Acme Corp")
            await session.commit()

            assert policy.tenant_id == tenant_id
            assert policy.ativa is True
            assert policy.versao == 1
            assert policy.vigente_desde == today_sao_paulo()
            assert policy.nome == "Política Padrão - Acme Corp"

            rules = (
                await session.scalars(
                    select(PolicyRule).where(PolicyRule.policy_id == policy.id)
                )
            ).all()

            assert len(rules) == len(DEFAULT_RULES_SPEC)
            assert len(rules) == 8

            for cat_name in STANDARD_CATEGORIES:
                cat_id = get_default_category_id(tenant_id, cat_name)
                cat_rules = [r for r in rules if r.category_id == cat_id]
                assert len(cat_rules) >= 1, f"Categoria {cat_name} deve ter pelo menos 1 regra padrão"
                for r in cat_rules:
                    assert r.unidade == "BRL"
                    assert r.valor is not None
                    assert r.valor > 0

            # Valida regra específica de alimentação
            alim_id = get_default_category_id(tenant_id, "Alimentação")
            alim_rules = {r.tipo: r.valor for r in rules if r.category_id == alim_id}
            assert alim_rules[PolicyRuleType.limite_por_dia] == Decimal("100.00")
            assert alim_rules[PolicyRuleType.comprovante_obrigatorio] == Decimal("30.00")

            # Valida regra de hospedagem
            hosp_id = get_default_category_id(tenant_id, "Hospedagem")
            hosp_rules = {r.tipo: r.valor for r in rules if r.category_id == hosp_id}
            assert hosp_rules[PolicyRuleType.limite_por_despesa] == Decimal("350.00")
            assert hosp_rules[PolicyRuleType.comprovante_obrigatorio] == Decimal("0.01")

        await engine.dispose()

    asyncio.run(scenario())


def test_seed_default_policy_is_idempotent():
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)

        tenant_id = uuid4()
        async with sessions() as session:
            tenant = Tenant(id=tenant_id, name="Beta Ltda", cnpj="98765432000188")
            session.add(tenant)
            await session.commit()

            policy_first = await seed_default_policy(session, tenant_id, "Beta Ltda")
            await session.commit()

            # Chamada subsequente (idempotente)
            policy_second = await seed_default_policy(session, tenant_id, "Beta Ltda")
            await session.commit()

            assert policy_first.id == policy_second.id

            policies = (
                await session.scalars(
                    select(ReimbursementPolicy).where(ReimbursementPolicy.tenant_id == tenant_id)
                )
            ).all()
            assert len(policies) == 1

        await engine.dispose()

    asyncio.run(scenario())


def test_seed_default_policy_with_explicit_category_ids():
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)

        tenant_id = uuid4()
        custom_categories = {
            "Alimentação": uuid4(),
            "Hospedagem": uuid4(),
            "Transporte": uuid4(),
            "Combustível": uuid4(),
            "Outros": uuid4(),
        }

        async with sessions() as session:
            tenant = Tenant(id=tenant_id, name="Gamma SA", cnpj="55555555000155")
            session.add(tenant)
            await session.commit()

            policy = await seed_default_policy(
                session, tenant_id, category_ids=custom_categories
            )
            await session.commit()

            rules = (
                await session.scalars(
                    select(PolicyRule).where(PolicyRule.policy_id == policy.id)
                )
            ).all()

            rule_cat_ids = {r.category_id for r in rules}
            for cat_id in custom_categories.values():
                assert cat_id in rule_cat_ids

        await engine.dispose()

    asyncio.run(scenario())


def test_admin_invitation_acceptance_activates_tenant_and_seeds_default_policy():
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)

        tenant_id = uuid4()
        raw_token = "valid-token-for-s3-14-onboarding"
        async with sessions() as session:
            tenant = Tenant(id=tenant_id, name="Nova Empresa Onboarding", cnpj="77777777000177", status="pendente")
            session.add(tenant)
            session.add(
                Invitation(
                    tenant_id=tenant_id,
                    email="primeiro.admin@empresa.com",
                    token_hash=hash_invitation_token(raw_token),
                    expires_at=datetime.now(timezone.utc) + timedelta(hours=24),
                    status=InvitationStatus.pending,
                )
            )
            await session.commit()

            # Aceitação do convite do primeiro Admin
            repo = SqlAlchemyInvitationRepository(session)
            await repo.accept(hash_invitation_token(raw_token), "Primeiro Admin", "senhaForte123")

            # Tenant deve estar ativo
            updated_tenant = await session.get(Tenant, tenant_id)
            assert updated_tenant.status == "ativo"

            # Política padrão deve ter sido criada e estar ativa
            policy = await session.scalar(
                select(ReimbursementPolicy).where(
                    ReimbursementPolicy.tenant_id == tenant_id,
                    ReimbursementPolicy.ativa.is_(True),
                )
            )
            assert policy is not None
            assert policy.versao == 1
            assert "Nova Empresa Onboarding" in policy.nome

            # Regras da política devem estar persistidas
            rules = (
                await session.scalars(
                    select(PolicyRule).where(PolicyRule.policy_id == policy.id)
                )
            ).all()
            assert len(rules) == 8

        await engine.dispose()

    asyncio.run(scenario())


def test_evaluate_expenses_against_default_seeded_policy():
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)

        tenant_id = uuid4()
        async with sessions() as session:
            tenant = Tenant(id=tenant_id, name="Test Evaluation Tenant", cnpj="88888888000188")
            session.add(tenant)
            await session.commit()

            await seed_default_policy(session, tenant_id, "Test Evaluation Tenant")
            await session.commit()

            service = PolicyVersionService(PolicyRepository(session))
            today = today_sao_paulo()

            alim_id = get_default_category_id(tenant_id, "Alimentação")
            hosp_id = get_default_category_id(tenant_id, "Hospedagem")
            transp_id = get_default_category_id(tenant_id, "Transporte")

            # 1. Alimentação R$ 25 com ou sem recibo (regra exige recibo acima de 30 e limite diário 100) -> Conforme
            res1 = await service.evaluate_expense(
                tenant_id,
                ExpenseInput(alim_id, "Alimentação", Decimal("25.00"), today, has_receipt=False),
                [],
            )
            assert res1.status == EvaluationStatus.conforme
            assert res1.reasons == ()

            # 2. Alimentação R$ 45 sem recibo (comprovante obrigatório acima de R$ 30) -> Violação
            res2 = await service.evaluate_expense(
                tenant_id,
                ExpenseInput(alim_id, "Alimentação", Decimal("45.00"), today, has_receipt=False),
                [],
            )
            assert res2.status == EvaluationStatus.violacao
            assert any("comprovante obrigatório" in r for r in res2.reasons)

            # 3. Alimentação R$ 110 com recibo (limite diário de R$ 100) -> Alerta
            res3 = await service.evaluate_expense(
                tenant_id,
                ExpenseInput(alim_id, "Alimentação", Decimal("110.00"), today, has_receipt=True),
                [],
            )
            assert res3.status == EvaluationStatus.alerta
            assert any("acima do limite de R$ 100,00" in r for r in res3.reasons)

            # 4. Hospedagem R$ 300 sem recibo (comprovante obrigatório acima de R$ 0,01) -> Violação
            res4 = await service.evaluate_expense(
                tenant_id,
                ExpenseInput(hosp_id, "Hospedagem", Decimal("300.00"), today, has_receipt=False),
                [],
            )
            assert res4.status == EvaluationStatus.violacao

            # 5. Hospedagem R$ 400 com recibo (limite por despesa é R$ 350) -> Alerta
            res5 = await service.evaluate_expense(
                tenant_id,
                ExpenseInput(hosp_id, "Hospedagem", Decimal("400.00"), today, has_receipt=True),
                [],
            )
            assert res5.status == EvaluationStatus.alerta
            assert any("acima do limite de R$ 350,00" in r for r in res5.reasons)

            # 6. Transporte R$ 180 com recibo (limite por despesa é R$ 150) -> Alerta
            res6 = await service.evaluate_expense(
                tenant_id,
                ExpenseInput(transp_id, "Transporte", Decimal("180.00"), today, has_receipt=True),
                [],
            )
            assert res6.status == EvaluationStatus.alerta

        await engine.dispose()

    asyncio.run(scenario())
