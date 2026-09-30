#Valida os dados enviados nas requisições da API com Pydantic.
from pydantic import BaseModel, EmailStr

class CreateInviteRequest(BaseModel):
    email: EmailStr
    role: str = "colaborador"

class AcceptInviteRequest(BaseModel):
    token: str
    password: str

class InviteResponse(BaseModel):
    id: str
    email: str
    role: str
    status: str