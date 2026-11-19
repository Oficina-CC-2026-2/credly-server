from collections.abc import AsyncGenerator
from typing import Annotated, Literal
from uuid import UUID, uuid4
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)
from sqlalchemy import or_, select
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.middleware.tenant_context import super_admin_context, tenant_context
from app.db.postgres.models import Expense, ExpenseCategory, PolicyRule, ReimbursementPolicy, Tenant
from app.db.session import async_session_factory
from app.domain.auth import AuthenticatedUser
from app.presentation.http.dependencies import get_current_user
from app.domain.cnpj import is_valid_cnpj, normalize_cnpj
from app.modules.policies.default_policy import seed_default_policy

class TenantCreate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: Annotated[str, StringConstraints(strip_whitespace=True,min_length=1,max_length=200)]
    cnpj: str
    plan: Annotated[str, StringConstraints(strip_whitespace=True,min_length=1,max_length=50)] = 'free'

    @field_validator('cnpj')
    @classmethod
    def validate_cnpj(cls, value: str) -> str:
        normalized = normalize_cnpj(value)
        if not is_valid_cnpj(normalized):
            raise ValueError('CNPJ inválido')
        return normalized

class TenantOut(BaseModel):
    id: UUID; name: str; cnpj: str; plan: str; status: Literal['active','suspended','pending']
class TenantPatch(BaseModel):
    model_config = ConfigDict(extra='forbid')
    # S3-03: strip antes de validar, para rejeitar nome só com espaços.
    name: Annotated[str, StringConstraints(strip_whitespace=True,min_length=1,max_length=200)]
class TenantAdminPatch(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: Annotated[str, StringConstraints(strip_whitespace=True,min_length=1,max_length=200)] | None = None
    cnpj: str | None = None
    plan: Annotated[str, StringConstraints(strip_whitespace=True,min_length=1,max_length=50)] | None = None

    @field_validator('cnpj')
    @classmethod
    def validate_cnpj(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = normalize_cnpj(value)
        if not is_valid_cnpj(normalized):
            raise ValueError('CNPJ inválido')
        return normalized

    @model_validator(mode='after')
    def require_change(self):
        if self.name is None and self.cnpj is None and self.plan is None:
            raise ValueError('Informe ao menos um campo para atualização')
        return self
class StatusPatch(BaseModel): status: Literal['active','suspended']
class CategoryWrite(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: Annotated[str, StringConstraints(strip_whitespace=True,min_length=1,max_length=100)]
class CategoryPatch(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: Annotated[str, StringConstraints(strip_whitespace=True,min_length=1,max_length=100)] | None=None
    active: bool | None=None
class CategoryOut(BaseModel): id: UUID; name: str; active: bool
class Progress(BaseModel):
    currentStep: Literal['empresa','categorias','politica','usuarios']; currentStepIndex: int=Field(ge=0,le=3); completedSteps: list[str]; status: Literal['in_progress','skipped','completed']; persistence: Literal['api']='api'

def tenant_out(t: Tenant):
    return TenantOut(id=t.id,name=t.name,cnpj=t.cnpj,plan=t.plan,status={'ativo':'active','suspenso':'suspended','pendente':'pending'}[t.status])

async def session():
    async with async_session_factory() as s: yield s
Session=Annotated[AsyncSession,Depends(session)]; User=Annotated[AuthenticatedUser,Depends(get_current_user)]

async def require_admin(user: User):
    if user.role!='admin' or user.tenant_id is None: raise HTTPException(403,'Apenas admin do tenant')
    token=tenant_context.set(str(user.tenant_id))
    try: yield user
    finally: tenant_context.reset(token)
Admin=Annotated[AuthenticatedUser,Depends(require_admin)]

async def require_tenant_user(user: User):
    if user.tenant_id is None or user.role not in {'admin', 'financeiro', 'colaborador'}:
        raise HTTPException(403, 'Usuário sem tenant')
    token = tenant_context.set(str(user.tenant_id))
    try:
        yield user
    finally:
        tenant_context.reset(token)

TenantUser = Annotated[AuthenticatedUser, Depends(require_tenant_user)]

tenants=APIRouter(prefix='/tenants',tags=['Tenants'])
@tenants.get('/me',response_model=TenantOut)
async def me(user: Admin, db: Session):
    token=tenant_context.set(str(user.tenant_id))
    try: t=await db.get(Tenant,user.tenant_id)
    finally: tenant_context.reset(token)
    if not t: raise HTTPException(404,'Tenant não encontrado')
    return tenant_out(t)
@tenants.patch('/me',response_model=TenantOut)
async def patch_me(body: TenantPatch,user:Admin,db:Session):
    token=tenant_context.set(str(user.tenant_id))
    try:
        t=await db.get(Tenant,user.tenant_id)
        if not t: raise HTTPException(404,'Tenant não encontrado')
        t.name=body.name; await db.commit(); await db.refresh(t)
    finally: tenant_context.reset(token)
    return tenant_out(t)
@tenants.post('',response_model=TenantOut,status_code=status.HTTP_201_CREATED)
async def create_tenant(body: TenantCreate, user: User, db: Session):
    if user.role != 'super_admin':
        raise HTTPException(status.HTTP_403_FORBIDDEN, 'Apenas super admin')
    # Generate the id before the connection checkout so PostgreSQL RLS receives
    # the new tenant context when the standard categories are inserted.
    tenant = Tenant(
        id=uuid4(),
        name=body.name,
        cnpj=body.cnpj,
        plan=body.plan,
        status='pendente',
    )
    super_token = super_admin_context.set(True)
    tenant_token = tenant_context.set(str(tenant.id))
    try:
        duplicate = await db.scalar(
            select(Tenant.id).where(Tenant.cnpj == body.cnpj)
            .execution_options(credly_rls_bypass=True)
        )
        if duplicate is not None:
            raise HTTPException(status.HTTP_409_CONFLICT, 'CNPJ já cadastrado')
        db.add(tenant)
        await db.flush()
        await seed_default_policy(db, tenant.id, tenant.name)
        await db.commit()
        await db.refresh(tenant)
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, 'CNPJ já cadastrado') from exc
    finally:
        tenant_context.reset(tenant_token)
        super_admin_context.reset(super_token)
    return tenant_out(tenant)

@tenants.get('',response_model=list[TenantOut])
async def list_tenants(user:User,db:Session,search:str|None=Query(None)):
    if user.role!='super_admin': raise HTTPException(403,'Apenas super admin')
    tok=super_admin_context.set(True)
    try:
        q=select(Tenant).execution_options(credly_rls_bypass=True)
        if search: q=q.where(or_(Tenant.name.ilike(f'%{search}%'),Tenant.cnpj.contains(search)))
        values=list((await db.scalars(q.order_by(Tenant.name))).all())
    finally: super_admin_context.reset(tok)
    return [tenant_out(t) for t in values]
@tenants.patch('/{tenant_id}/status',response_model=TenantOut)
async def change_status(tenant_id:UUID,body:StatusPatch,user:User,db:Session):
    if user.role!='super_admin': raise HTTPException(403,'Apenas super admin')
    tok=super_admin_context.set(True)
    try:
        t=await db.scalar(select(Tenant).where(Tenant.id==tenant_id).execution_options(credly_rls_bypass=True))
        if not t: raise HTTPException(404,'Tenant não encontrado')
        t.status='ativo' if body.status=='active' else 'suspenso'; await db.commit(); await db.refresh(t)
    finally: super_admin_context.reset(tok)
    return tenant_out(t)

@tenants.patch('/{tenant_id}',response_model=TenantOut)
async def update_tenant(
    tenant_id: UUID, body: TenantAdminPatch, user: User, db: Session
):
    if user.role != 'super_admin':
        raise HTTPException(403, 'Apenas super admin')
    tok = super_admin_context.set(True)
    try:
        tenant = await db.scalar(
            select(Tenant).where(Tenant.id == tenant_id)
            .execution_options(credly_rls_bypass=True)
        )
        if tenant is None:
            raise HTTPException(404, 'Tenant não encontrado')
        if body.cnpj is not None and body.cnpj != tenant.cnpj:
            duplicate = await db.scalar(
                select(Tenant.id).where(
                    Tenant.cnpj == body.cnpj,
                    Tenant.id != tenant_id,
                ).execution_options(credly_rls_bypass=True)
            )
            if duplicate is not None:
                raise HTTPException(409, 'CNPJ já cadastrado')
        for field, value in body.model_dump(exclude_none=True).items():
            setattr(tenant, field, value)
        try:
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            raise HTTPException(409, 'CNPJ já cadastrado') from exc
        await db.refresh(tenant)
        return tenant_out(tenant)
    finally:
        super_admin_context.reset(tok)

categories=APIRouter(prefix='/categories',tags=['Categorias'])
CatAdmin = Admin
@categories.get('',response_model=list[CategoryOut])
async def list_cat(user:TenantUser,db:Session):
    query = select(ExpenseCategory).where(ExpenseCategory.tenant_id == user.tenant_id)
    if user.role != 'admin':
        query = query.where(ExpenseCategory.active.is_(True))
    return list((await db.scalars(query.order_by(ExpenseCategory.name))).all())
@categories.post('',response_model=CategoryOut,status_code=201)
async def create_cat(body:CategoryWrite,user:CatAdmin,db:Session):
    item=ExpenseCategory(tenant_id=user.tenant_id,name=body.name); db.add(item)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(409,'Categoria já cadastrada') from exc
    await db.refresh(item); return item
@categories.patch('/{category_id}',response_model=CategoryOut)
async def patch_cat(category_id:UUID,body:CategoryPatch,user:CatAdmin,db:Session):
    item=await db.scalar(select(ExpenseCategory).where(ExpenseCategory.id==category_id,ExpenseCategory.tenant_id==user.tenant_id))
    if not item: raise HTTPException(404,'Categoria não encontrada')
    if body.name is not None: item.name=body.name
    if body.active is not None: item.active=body.active
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback(); raise HTTPException(409,'Categoria já cadastrada') from exc
    await db.refresh(item); return item
@categories.delete('/{category_id}',status_code=204)
async def delete_cat(category_id:UUID,user:CatAdmin,db:Session):
    item=await db.scalar(select(ExpenseCategory).where(ExpenseCategory.id==category_id,ExpenseCategory.tenant_id==user.tenant_id))
    if not item: raise HTTPException(404,'Categoria não encontrada')
    in_use_by_rule = await db.scalar(
        select(PolicyRule.id).join(ReimbursementPolicy).where(
            PolicyRule.category_id == category_id,
            ReimbursementPolicy.tenant_id == user.tenant_id,
        ).limit(1)
    )
    in_use_by_expense = await db.scalar(
        select(Expense.id).where(
            Expense.category_id == category_id,
            Expense.tenant_id == user.tenant_id,
        ).limit(1)
    )
    if in_use_by_rule is not None or in_use_by_expense is not None:
        raise HTTPException(409,'Categoria em uso não pode ser excluída; desative-a')
    await db.delete(item)
    try:
        await db.commit()
    except (IntegrityError, DBAPIError) as exc:
        # Outra referência (ex.: despesa criada entre a checagem e o delete, previsões):
        # nunca devolve 500 por violação de chave estrangeira ou RLS.
        await db.rollback()
        raise HTTPException(409,'Categoria em uso não pode ser excluída; desative-a') from exc
    return Response(status_code=204)

onboarding=APIRouter(prefix='/onboarding',tags=['Onboarding'])
def initial(): return Progress(currentStep='empresa',currentStepIndex=0,completedSteps=[],status='in_progress')
@onboarding.get('/me',response_model=Progress)
async def get_progress(user:Admin,db:Session):
    t=await db.get(Tenant,user.tenant_id); return Progress.model_validate(t.onboarding_progress) if t.onboarding_progress else initial()
@onboarding.patch('/me',response_model=Progress)
async def save_progress(body:Progress,user:Admin,db:Session):
    t=await db.get(Tenant,user.tenant_id); t.onboarding_progress=body.model_dump(); await db.commit(); return body
@onboarding.post('/me/complete',response_model=Progress)
async def complete(user:Admin,db:Session):
    body=Progress(currentStep='usuarios',currentStepIndex=3,completedSteps=['empresa','categorias','politica','usuarios'],status='completed'); t=await db.get(Tenant,user.tenant_id); t.onboarding_progress=body.model_dump(); t.onboarding_completed=True; await db.commit(); return body
@onboarding.delete('/me',status_code=204)
async def reset(user:Admin,db:Session):
    t=await db.get(Tenant,user.tenant_id); t.onboarding_progress=None; t.onboarding_completed=False; await db.commit(); return Response(status_code=204)
