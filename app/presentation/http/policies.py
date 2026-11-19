from collections.abc import AsyncGenerator
from datetime import date
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.middleware.tenant_context import tenant_context
from app.db.mongo.collections import (
    PolicyAuditCollection,
    get_policy_audit_collection,
)
from app.db.policy_repository import PolicyRepository
from app.db.session import async_session_factory
from app.domain.auth import AuthenticatedUser
from app.modules.policies.engine import RULE_VIOLATED, RULE_WARNING, ExpenseInput
from app.modules.policies.service import PolicyVersionService
from app.presentation.http.dependencies import get_current_user
from app.presentation.http.policy_schemas import (
    AppliedRuleResponse,
    PolicyCreate,
    PolicyResponse,
    PolicyUpdate,
    RuleCreate,
    RuleResponse,
    RuleUpdate,
    SimulationRequest,
    SimulationResponse,
)


async def require_policy_admin(
    current_user: Annotated[AuthenticatedUser, Depends(get_current_user)],
) -> AsyncGenerator[AuthenticatedUser, None]:
    if current_user.role != "admin":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Operation not permitted")
    if current_user.tenant_id is None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Identidade autenticada sem tenant válido",
        )

    context_token = tenant_context.set(str(current_user.tenant_id))
    try:
        yield current_user
    finally:
        tenant_context.reset(context_token)


async def get_policy_session() -> AsyncGenerator[AsyncSession, None]:
    async with async_session_factory() as session:
        yield session


def get_policy_repository(
    _user: Annotated[AuthenticatedUser, Depends(require_policy_admin)],
    session: Annotated[AsyncSession, Depends(get_policy_session)],
) -> PolicyRepository:
    # Depending on require_policy_admin ensures RLS context exists before checkout.
    return PolicyRepository(session)


def get_policy_audit_collection_dep() -> PolicyAuditCollection:
    return get_policy_audit_collection()


def get_policy_version_service(
    repository: Annotated[PolicyRepository, Depends(get_policy_repository)],
    audit_collection: Annotated[
        PolicyAuditCollection, Depends(get_policy_audit_collection_dep)
    ],
) -> PolicyVersionService:
    return PolicyVersionService(repository, audit_collection=audit_collection)


router = APIRouter(prefix="/policies", tags=["Políticas de reembolso"])
Admin = Annotated[AuthenticatedUser, Depends(require_policy_admin)]
Repository = Annotated[PolicyRepository, Depends(get_policy_repository)]
VersionService = Annotated[PolicyVersionService, Depends(get_policy_version_service)]
AuditCollectionDep = Annotated[
    PolicyAuditCollection, Depends(get_policy_audit_collection_dep)
]


def tenant_id_from(user: AuthenticatedUser) -> UUID:
    if user.tenant_id is None:  # Defensive: require_policy_admin already rejects it.
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Identidade autenticada sem tenant válido",
        )
    return user.tenant_id


@router.post("", response_model=PolicyResponse, status_code=status.HTTP_201_CREATED)
async def create_policy(body: PolicyCreate, user: Admin, service: VersionService):
    return await service.create_policy(tenant_id_from(user), user.id, body.model_dump())


@router.get("", response_model=list[PolicyResponse])
async def list_policies(user: Admin, repository: Repository):
    return await repository.list_policies(tenant_id_from(user))


@router.get("/audit", response_model=list[dict])
async def list_audit_logs(user: Admin, audit_collection: AuditCollectionDep):
    return await audit_collection.find_by_tenant(tenant_id_from(user))


@router.get("/effective", response_model=PolicyResponse)
async def get_effective_policy(
    expense_date: date, user: Admin, service: VersionService
):
    return await service.policy_for_expense_date(tenant_id_from(user), expense_date)


@router.post("/{policy_id}/simulate", response_model=SimulationResponse)
async def simulate_policy(
    policy_id: UUID,
    body: SimulationRequest,
    user: Admin,
    repository: Repository,
    service: VersionService,
):
    tenant_id = tenant_id_from(user)
    category_name = await repository.get_category_name(body.category_id, tenant_id)
    expense = ExpenseInput(
        category_id=body.category_id,
        category_name=category_name or "Categoria",
        amount=body.amount,
        expense_date=body.expense_date,
        has_receipt=body.has_receipt,
    )
    result, applied = await service.simulate_detailed(policy_id, tenant_id, expense)
    return SimulationResponse(
        status=result.status.value,
        reasons=list(result.reasons),
        warnings=[a.reason for a in applied if a.outcome == RULE_WARNING],
        violations=[a.reason for a in applied if a.outcome == RULE_VIOLATED],
        applied_rules=[
            AppliedRuleResponse(
                id=str(a.rule.id) if a.rule.id is not None
                else f"{a.rule.tipo.value}:{a.rule.category_id}",
                label=a.label,
                outcome=a.outcome,
            )
            for a in applied
        ],
    )


@router.get("/{policy_id}", response_model=PolicyResponse)
async def get_policy(policy_id: UUID, user: Admin, repository: Repository):
    return await repository.get_policy(policy_id, tenant_id_from(user))


@router.get("/{policy_id}/audit", response_model=list[dict])
async def list_policy_audit_logs(
    policy_id: UUID, user: Admin, audit_collection: AuditCollectionDep
):
    return await audit_collection.find_by_tenant(tenant_id_from(user), policy_id)


@router.patch("/{policy_id}", response_model=PolicyResponse)
async def update_policy(
    policy_id: UUID, body: PolicyUpdate, user: Admin, service: VersionService
):
    return await service.edit_active_policy(
        policy_id,
        tenant_id_from(user),
        body.model_dump(exclude_unset=True),
        user_id=user.id,
    )


@router.delete("/{policy_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_policy(
    policy_id: UUID, user: Admin, service: VersionService
) -> Response:
    await service.delete_policy(policy_id, tenant_id_from(user), user_id=user.id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{policy_id}/rules",
    response_model=RuleResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_rule(
    policy_id: UUID, body: RuleCreate, user: Admin, service: VersionService,
    response: Response,
):
    rule = await service.create_rule(
        policy_id, tenant_id_from(user), user.id, body.model_dump()
    )
    response.headers["X-Policy-Id"] = str(rule.policy_id)
    response.headers["X-Policy-Version"] = str(rule._policy_version)
    return rule


@router.get("/{policy_id}/rules", response_model=list[RuleResponse])
async def list_rules(policy_id: UUID, user: Admin, repository: Repository):
    return await repository.list_rules(policy_id, tenant_id_from(user))


@router.get("/{policy_id}/rules/{rule_id}", response_model=RuleResponse)
async def get_rule(
    policy_id: UUID, rule_id: UUID, user: Admin, repository: Repository
):
    return await repository.get_rule(policy_id, rule_id, tenant_id_from(user))


@router.patch("/{policy_id}/rules/{rule_id}", response_model=RuleResponse)
async def update_rule(
    policy_id: UUID,
    rule_id: UUID,
    body: RuleUpdate,
    user: Admin,
    service: VersionService,
    response: Response,
):
    rule = await service.update_rule(
        policy_id,
        rule_id,
        tenant_id_from(user),
        user.id,
        body.model_dump(exclude_unset=True),
    )
    response.headers["X-Policy-Id"] = str(rule.policy_id)
    response.headers["X-Policy-Version"] = str(rule._policy_version)
    return rule


@router.delete(
    "/{policy_id}/rules/{rule_id}", status_code=status.HTTP_204_NO_CONTENT
)
async def delete_rule(
    policy_id: UUID, rule_id: UUID, user: Admin, service: VersionService,
    response: Response,
) -> Response:
    resulting_policy_id, version = await service.delete_rule(
        policy_id, rule_id, tenant_id_from(user), user.id
    )
    response.headers["X-Policy-Id"] = str(resulting_policy_id)
    response.headers["X-Policy-Version"] = str(version)
    response.status_code = status.HTTP_204_NO_CONTENT
    return response
