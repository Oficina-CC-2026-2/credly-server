# Middleware: Controle de Acesso (RBAC) e Isolamento (Tenant)

Este módulo centraliza os middlewares e dependências de segurança cruciais para a aplicação.

## RBAC - Role-Based Access Control (`rbac.py`)

A política de autorização da Credly segue o princípio do **Deny by Default** (Negar por Padrão). Nenhuma rota deve ser publicamente acessível a menos que explicitamente definida, e nenhum papel herda permissões de outro.

### Regra Crítica: Separação de Escopo Cross-Tenant vs Single-Tenant
O papel de `super_admin` é desenhado para administrar toda a plataforma (Cross-Tenant). Ele **não** herda permissões de um `admin` de tenant. Se um `super_admin` tentar acessar uma rota exclusiva de `admin` de empresa (como gerenciar aprovações do dia a dia), ele receberá `403 Forbidden`. Isso evita danos acidentais e reforça o princípio do menor privilégio (PoLP).

### Matriz de Papéis e Rotas

| Papel (Role) | Escopo de Atuação | Exemplo de Rota Permitida | Rotas Negadas |
| :--- | :--- | :--- | :--- |
| **`super_admin`** | Plataforma (Cross-Tenant) | `GET /admin/metrics/global`<br>`POST /admin/tenants/new` | Operações do dia a dia de inquilinos (`403 Forbidden`). |
| **`admin` (Gestor)** | Inquilino (Single-Tenant) | `POST /expenses/{id}/approve`<br>`PUT /users/{id}/role` | Rotas globais (`super_admin`) ou rotas exclusivas do financeiro. |
| **`financeiro`** | Inquilino (Single-Tenant) | `POST /payments/pix/process`<br>`GET /reports/financial` | Aprovações gerenciais (`admin`) e sistema global. |
| **`colaborador`** | Inquilino (Single-Tenant) | `POST /expenses`<br>`GET /expenses/me` | Qualquer operação financeira ou gerencial (`403 Forbidden`). |

---

### Exemplo de Uso (FastAPI)

```python
from fastapi import APIRouter, Depends
from app.core.middleware.rbac import require_role

router = APIRouter()

# Apenas gestores podem aprovar despesas
@router.post("/expenses/{id}/approve")
async def approve_expense(
    id: str,
    user = Depends(require_role(["admin"]))
):
    return {"status": "Aprovado"}

# Apenas financeiro pode liquidar pagamentos
@router.post("/payments/pix/process")
async def process_pix(
    user = Depends(require_role(["financeiro"]))
):
    return {"status": "Processado"}
```
