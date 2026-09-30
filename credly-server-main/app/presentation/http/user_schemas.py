# Schemas Pydantic para validar os dados das requisições do CRUD de usuários.
from pydantic import BaseModel, EmailStr
from typing import Optional

class CreateUserRequest(BaseModel):
    email: EmailStr
    role: str = "user"  # padrão "user" / colaborador (NUNCA permite passar tenant_id aqui)

class UpdateUserRequest(BaseModel):
    name: Optional[str] = None
    role: Optional[str] = None

class UserResponse(BaseModel):
    id: str
    name: Optional[str]
    email: str
    tenant_id: str
    role: str
    is_active: bool 