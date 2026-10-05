from collections.abc import AsyncGenerator
from typing import Annotated, Literal
from uuid import UUID
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.middleware.tenant_context import super_admin_context, tenant_context
from app.db.postgres.models import ExpenseCategory, Tenant
from app.db.session import async_session_factory
from app.domain.auth import AuthenticatedUser
from app.presentation.http.dependencies import get_current_user

class TenantOut(BaseModel):
    id: UUID; name: str; cnpj: str; plan: str; status: Literal['active','suspended','pending']
class TenantPatch(BaseModel):
    model_config = ConfigDict(extra='forbid')
    # S3-03: strip antes de validar, para rejeitar nome só com espaços.
    name: Annotated[str, StringConstraints(strip_whitespace=True,min_length=1,max_length=200)]
class StatusPatch(BaseModel): status: Literal['active','suspended']
class CategoryWrite(BaseModel): name: str = Field(min_length=1,max_length=100)
class CategoryPatch(BaseModel): name: str | None=None; active: bool | None=None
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

categories=APIRouter(prefix='/categories',tags=['Categorias'])
CatAdmin = Admin
@categories.get('',response_model=list[CategoryOut])
async def list_cat(user:CatAdmin,db:Session): return list((await db.scalars(select(ExpenseCategory).where(ExpenseCategory.tenant_id==user.tenant_id).order_by(ExpenseCategory.name))).all())
@categories.post('',response_model=CategoryOut,status_code=201)
async def create_cat(body:CategoryWrite,user:CatAdmin,db:Session):
    item=ExpenseCategory(tenant_id=user.tenant_id,name=body.name.strip()); db.add(item); await db.commit(); await db.refresh(item); return item
@categories.patch('/{category_id}',response_model=CategoryOut)
async def patch_cat(category_id:UUID,body:CategoryPatch,user:CatAdmin,db:Session):
    item=await db.scalar(select(ExpenseCategory).where(ExpenseCategory.id==category_id,ExpenseCategory.tenant_id==user.tenant_id))
    if not item: raise HTTPException(404,'Categoria não encontrada')
    if body.name is not None: item.name=body.name.strip()
    if body.active is not None: item.active=body.active
    await db.commit(); await db.refresh(item); return item
@categories.delete('/{category_id}',status_code=204)
async def delete_cat(category_id:UUID,user:CatAdmin,db:Session):
    item=await db.scalar(select(ExpenseCategory).where(ExpenseCategory.id==category_id,ExpenseCategory.tenant_id==user.tenant_id))
    if not item: raise HTTPException(404,'Categoria não encontrada')
    await db.delete(item); await db.commit(); return Response(status_code=204)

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
