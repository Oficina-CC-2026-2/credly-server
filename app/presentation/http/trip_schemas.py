"""Contrato HTTP do épico Viagens & Despesas (S4-09).

Schemas Pydantic com exemplos e a documentação OpenAPI de cada rota das
histórias S4-02 a S4-06. As rotas usam ``ENDPOINT_DOCS`` no decorator para
que o Swagger mostre o mesmo resumo, exemplos e códigos de erro combinados
com o time mobile, por exemplo::

    @router.post("", status_code=201, **ENDPOINT_DOCS["create_trip"])
"""
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.db.postgres.models import ReceiptOcrStatus, TripStatus
from app.modules.expenses.ocr import OcrExtraction
from app.presentation.http.auth import ErrorResponse
from app.presentation.http.money import Money


City = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=150)]
ObjectKey = Annotated[str, StringConstraints(min_length=1, max_length=1024)]
PolicyStatus = Literal["conforme", "alerta", "violacao"]

TENANT_ID = "bc715849-43e7-4ffd-9a02-f1d886be6567"
USER_ID = "00000000-0000-0000-0000-000000000201"
TRIP_ID = "6f1c2a8e-3b4d-4c5e-9f60-7a8b9c0d1e2f"
EXPENSE_ID = "9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d"
FOOD_ID = "30000000-0000-0000-0000-000000000001"
LODGING_ID = "30000000-0000-0000-0000-000000000002"
OBJECT_KEY = f"{TENANT_ID}/receipts/4d3c2b1a-0f9e-4d8c-b7a6-5e4d3c2b1a0f.jpg"


class TripCreate(BaseModel):
    """Abertura de viagem (S4-02). tenant_id e user_id vêm do token."""

    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{
        "origin_city": "Brasília",
        "start_date": "2026-10-20",
    }]})

    origin_city: City
    start_date: date


class DecidedBy(BaseModel):
    """Quem aprovou ou rejeitou a viagem."""

    id: UUID
    name: str


class TripResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True, json_schema_extra={"examples": [{
        "id": TRIP_ID,
        "tenant_id": TENANT_ID,
        "user_id": USER_ID,
        "origin_city": "Brasília",
        "start_date": "2026-10-20",
        "end_date": None,
        "status": "aberta",
        "created_at": "2026-10-20T09:12:00-03:00",
        "rejection_reason": None,
        "submitted_at": None,
        "decided_at": None,
        "decided_by": None,
    }]})

    id: UUID
    tenant_id: UUID
    user_id: UUID
    origin_city: str
    start_date: date
    end_date: date | None
    status: TripStatus
    created_at: datetime
    rejection_reason: str | None = Field(
        default=None,
        description="Motivo informado na rejeição. Fica na viagem reaberta até um novo envio.",
    )
    submitted_at: datetime | None = Field(
        default=None, description="Quando a viagem foi enviada para aprovação."
    )
    decided_at: datetime | None = Field(
        default=None, description="Quando foi aprovada ou rejeitada; null enquanto aberta ou pendente."
    )
    decided_by: DecidedBy | None = Field(
        default=None,
        description="Gestor que decidiu. Viagens decididas antes desta versão ficam com null.",
    )


class TripListResponse(BaseModel):
    """Listagem paginada: colaborador vê as próprias; Admin e Financeiro veem as do tenant."""

    model_config = ConfigDict(json_schema_extra={"examples": [{
        "items": [TripResponse.model_config["json_schema_extra"]["examples"][0]],
        "page": 1,
        "page_size": 20,
        "total": 1,
    }]})

    items: list[TripResponse]
    page: int = Field(ge=1)
    page_size: int = Field(ge=1, le=200)
    total: int = Field(ge=0)


class CategoryTotal(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "category_id": FOOD_ID,
        "category_name": "Alimentação",
        "total": "200.00",
        "expense_count": 2,
    }]})

    category_id: UUID
    category_name: str
    total: Decimal
    expense_count: int = Field(ge=0)


class ReceiptResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True, json_schema_extra={"examples": [{
        "id": "5e4d3c2b-1a0f-4e9d-8c7b-6a5f4e3d2c1b",
        "object_key": OBJECT_KEY,
        "ocr_status": "pendente",
    }]})

    id: UUID
    object_key: str
    ocr_status: ReceiptOcrStatus


class ExpenseCreate(BaseModel):
    """Registro de despesa (S4-04). O valor é digitado pelo colaborador."""

    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{
        "category_id": FOOD_ID,
        "amount": "120.00",
        "expense_date": "2026-10-21",
        "idempotency_key": "550e8400-e29b-41d4-a716-446655440000",
        "object_key": OBJECT_KEY,
        "has_receipt": True,
    }]})

    category_id: UUID
    amount: Money
    expense_date: date
    idempotency_key: UUID | None = Field(
        default=None,
        description="Identificador estável gerado pelo app para impedir duplicação no reenvio.",
    )
    object_key: ObjectKey | None = Field(
        default=None,
        description="Chave devolvida por POST /uploads/receipts; omitir quando não há nota.",
    )
    has_receipt: bool | None = Field(
        default=None,
        description="Opcional (o app mobile envia). Se vier, precisa bater com a object_key.",
    )

    @model_validator(mode="after")
    def receipt_flag_matches_object_key(self):
        if self.has_receipt is not None and self.has_receipt != (self.object_key is not None):
            raise ValueError("has_receipt deve ser true somente quando object_key é enviada")
        return self


class ExpenseUpdate(BaseModel):
    """Edição parcial (S4-05); a política é reavaliada após salvar."""

    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{
        "amount": "75.50",
    }]})

    category_id: UUID | None = None
    amount: Money | None = None
    expense_date: date | None = None
    object_key: ObjectKey | None = None

    @model_validator(mode="before")
    @classmethod
    def reject_empty_or_null(cls, data: Any) -> Any:
        if isinstance(data, dict):
            if not data:
                raise ValueError("Informe ao menos um campo para atualização")
            nulls = sorted(key for key, value in data.items() if value is None)
            if nulls:
                raise ValueError(f"Campos não aceitam null: {', '.join(nulls)}")
        return data


class ExpenseOcrCorrectionInput(BaseModel):
    """Valores finais confirmados pelo colaborador ou Admin."""

    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{
        "amount": "148.90",
        "category_id": FOOD_ID,
        "expense_date": "2026-10-21",
    }]})

    amount: Money
    category_id: UUID
    expense_date: date


class ExpenseResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True, json_schema_extra={"examples": [{
        "id": EXPENSE_ID,
        "trip_id": TRIP_ID,
        "category_id": FOOD_ID,
        "amount": "120.00",
        "expense_date": "2026-10-21",
        "status": "registrada",
        "policy_status": "alerta",
        "policy_reasons": ["Alimentação: R$ 120,00 acima do limite de R$ 80,00"],
        "idempotency_key": "550e8400-e29b-41d4-a716-446655440000",
        "ocr_status": "pendente",
        "receipt": ReceiptResponse.model_config["json_schema_extra"]["examples"][0],
    }]})

    id: UUID
    trip_id: UUID
    category_id: UUID
    amount: Decimal
    expense_date: date
    status: str
    policy_status: PolicyStatus | None
    policy_reasons: list[str]
    ocr_status: ReceiptOcrStatus | None = Field(
        default=None,
        description="Cópia de receipt.ocr_status na raiz, lida pelo app mobile; null sem nota.",
    )
    receipt: ReceiptResponse | None
    idempotency_key: UUID | None = None


class ExpenseOcrResponse(BaseModel):
    """Dados atuais da despesa e sugestões normalizadas, quando disponíveis."""

    model_config = ConfigDict(json_schema_extra={"examples": [
        {
            "expense_id": EXPENSE_ID,
            "amount": "120.00",
            "category_id": FOOD_ID,
            "expense_date": "2026-10-21",
            "status": "validado",
            "ocr_status": "concluido",
            "extraction": {
                "amount": "120.00",
                "category_id": FOOD_ID,
                "expense_date": "2026-10-21",
                "confidence": "0.98",
            },
        },
        {
            "expense_id": EXPENSE_ID,
            "amount": "75.50",
            "category_id": LODGING_ID,
            "expense_date": "2026-10-21",
            "status": "revisar",
            "ocr_status": "concluido",
            "extraction": {
                "amount": "120.00",
                "category_id": FOOD_ID,
                "expense_date": None,
                "confidence": "0.45",
            },
        },
        {
            "expense_id": EXPENSE_ID,
            "amount": "75.50",
            "category_id": LODGING_ID,
            "expense_date": "2026-10-21",
            "status": "registrada",
            "ocr_status": "pendente",
            "extraction": None,
        },
    ]})

    expense_id: UUID
    amount: Decimal
    category_id: UUID
    expense_date: date
    status: str
    ocr_status: ReceiptOcrStatus | None
    extraction: OcrExtraction | None


class TripDetailResponse(TripResponse):
    """Viagem com despesas e total parcial por categoria (S4-02)."""

    model_config = ConfigDict(from_attributes=True, json_schema_extra={"examples": [{
        **TripResponse.model_config["json_schema_extra"]["examples"][0],
        "expenses": [ExpenseResponse.model_config["json_schema_extra"]["examples"][0]],
        "totals_by_category": [{
            "category_id": FOOD_ID,
            "category_name": "Alimentação",
            "total": "120.00",
            "expense_count": 1,
        }],
        "total": "120.00",
    }]})

    expenses: list[ExpenseResponse]
    totals_by_category: list[CategoryTotal]
    total: Decimal


class TripClose(BaseModel):
    """Encerramento (S4-06). Sem end_date, o servidor usa a data de hoje."""

    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{
        "end_date": "2026-10-24",
    }]})

    end_date: date | None = None


class TripSummary(BaseModel):
    """Resumo consolidado salvo no encerramento; alimenta o preditivo (Sprint 8)."""

    model_config = ConfigDict(from_attributes=True, json_schema_extra={"examples": [{
        "total": "1450.00",
        "expense_count": 5,
        "totals_by_category": [
            {"category_id": LODGING_ID, "category_name": "Hospedagem",
             "total": "1250.00", "expense_count": 3},
            {"category_id": FOOD_ID, "category_name": "Alimentação",
             "total": "200.00", "expense_count": 2},
        ],
        "closed_at": "2026-10-24T18:40:00-03:00",
    }]})

    total: Decimal
    expense_count: int = Field(ge=0)
    totals_by_category: list[CategoryTotal]
    closed_at: datetime


class TripCloseResponse(TripResponse):
    model_config = ConfigDict(from_attributes=True, json_schema_extra={"examples": [{
        **TripResponse.model_config["json_schema_extra"]["examples"][0],
        "end_date": "2026-10-24",
        "status": "aguardando_aprovacao",
        "summary": TripSummary.model_config["json_schema_extra"]["examples"][0],
    }]})

    summary: TripSummary


class RejectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{
        "reason": "Despesa sem comprovante válido",
    }]})

    reason: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=500),
    ]


class PendingTripResponse(TripResponse):
    """Item da fila de aprovação (S5-07) com o indicador de conformidade (S5-14)."""

    expense_count: int = Field(ge=0)
    total: Decimal
    compliant: bool = Field(
        description="Todas as despesas estão `conforme` com a política, sem rejeição, "
        "revisão ou OCR pendente. Só viagens conformes entram na aprovação em lote."
    )
    noncompliance_reason: str | None = None


class PendingTripListResponse(BaseModel):
    items: list[PendingTripResponse]
    page: int = Field(ge=1)
    page_size: int = Field(ge=1, le=100)
    total: int


BATCH_APPROVAL_LIMIT = 50


class BatchApprovalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{
        "trip_ids": [
            "3f2a6c1e-9b7d-4e21-8a55-0c1d2e3f4a5b",
            "7c8d9e0f-1a2b-4c3d-9e8f-7a6b5c4d3e2f",
        ],
    }]})

    trip_ids: list[UUID] = Field(min_length=1, max_length=BATCH_APPROVAL_LIMIT)


BatchSkipCode = Literal["nao_encontrada", "propria_viagem", "fora_da_fila", "nao_conforme"]


class BatchSkippedTrip(BaseModel):
    trip_id: UUID
    code: BatchSkipCode
    reason: str


class BatchApprovalResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "batch_id": "9a8b7c6d-5e4f-4a3b-2c1d-0e9f8a7b6c5d",
        "approved": [TripResponse.model_config["json_schema_extra"]["examples"][0]
                     | {"status": "aprovada", "end_date": "2026-10-24"}],
        "skipped": [{
            "trip_id": "7c8d9e0f-1a2b-4c3d-9e8f-7a6b5c4d3e2f",
            "code": "nao_conforme",
            "reason": "Há despesa com alerta ou violação de política",
        }],
    }]})

    batch_id: UUID
    approved: list[TripResponse]
    skipped: list[BatchSkippedTrip]
def _error(description: str, detail: str) -> dict[str, Any]:
    return {
        "model": ErrorResponse,
        "description": description,
        "content": {"application/json": {"example": {"detail": detail}}},
    }


UNAUTHORIZED = _error("Token ausente, inválido ou expirado.", "Não autenticado")
TENANT_SUSPENDED = _error(
    "Tenant suspenso ou usuário sem tenant (Super Admin).", "Tenant suspenso"
)
TRIP_NOT_FOUND = _error(
    "Viagem não existe, é de outro tenant ou de outro colaborador.",
    "Viagem não encontrada",
)
EXPENSE_NOT_FOUND = _error(
    "Despesa não existe, é de outro tenant ou de outro colaborador.",
    "Despesa não encontrada",
)
TRIP_CLOSED = _error(
    "A viagem está encerrada e não aceita alterações.", "Viagem encerrada"
)
VALIDATION = {
    "description": "Corpo ou parâmetros inválidos (formato, valor ≤ 0, mais de 2 casas, "
    "data antes do início da viagem, campo desconhecido).",
}


ENDPOINT_DOCS: dict[str, dict[str, Any]] = {
    "create_trip": {
        "summary": "Abrir viagem",
        "description": "Cria a viagem com status `aberta`; tenant_id e user_id vêm do token.",
        "response_model": TripResponse,
        "responses": {401: UNAUTHORIZED, 403: TENANT_SUSPENDED, 422: VALIDATION},
    },
    "list_trips": {
        "summary": "Listar viagens",
        "description": "Paginação por `page` (≥ 1) e `page_size` (1–100, padrão 20) ou, "
        "alternativamente, por janela com `limit` (1–200, padrão 50 quando só `offset` vem) e "
        "`offset` (≥ 0); a janela tem prioridade e a resposta mantém `page`/`page_size`/`total`. "
        "Filtros opcionais: `status`, `from` e `to` (inclusivos, sobre a data de início da "
        "viagem), `user_id`. Colaborador vê só as próprias viagens; Admin e Financeiro veem as "
        "do tenant (o Financeiro só lê, não decide).",
        "response_model": TripListResponse,
        "responses": {401: UNAUTHORIZED, 403: TENANT_SUSPENDED, 422: VALIDATION},
    },
    "get_trip": {
        "summary": "Consultar viagem",
        "description": "Traz as despesas e o total parcial por categoria. Colaborador lê só as "
        "próprias; Admin e Financeiro leem qualquer viagem do tenant.",
        "response_model": TripDetailResponse,
        "responses": {401: UNAUTHORIZED, 403: TENANT_SUSPENDED, 404: TRIP_NOT_FOUND},
    },
    "close_trip": {
        "summary": "Encerrar viagem",
        "description": "Envia a viagem para `aguardando_aprovacao`, grava end_date e salva "
        "o resumo consolidado. Viagem sem despesas e despesas em processamento ou revisão "
        "impedem o envio (`409`). Só o colaborador dono da viagem a encerra.",
        "response_model": TripCloseResponse,
        "responses": {
            401: UNAUTHORIZED,
            403: TENANT_SUSPENDED,
            404: TRIP_NOT_FOUND,
            409: _error(
                "A viagem já foi encerrada, não tem despesas (\"Viagem sem despesas não pode "
                "ser enviada para aprovação\"), tem despesa rejeitada ou tem despesas em "
                "processamento ou revisão.",
                "Viagem encerrada",
            ),
            422: VALIDATION,
        },
    },
    "create_expense": {
        "summary": "Registrar despesa",
        "description": "Avalia a despesa na política vigente (S3-12) e devolve o resultado; "
        "com object_key, cria a nota com ocr_status `pendente`.",
        "response_model": ExpenseResponse,
        "responses": {
            401: UNAUTHORIZED,
            403: TENANT_SUSPENDED,
            404: TRIP_NOT_FOUND,
            409: TRIP_CLOSED,
            422: VALIDATION,
        },
    },
    "get_expense_ocr": {
        "summary": "Consultar resultado do OCR de uma despesa",
        "description": (
            "Disponível ao colaborador dono da despesa e ao Admin do tenant. "
            "Os campos na raiz são os dados persistidos; extraction contém as sugestões do OCR. "
            "Sem resultado vinculado, extraction é null. Texto bruto, resposta bruta do LLM e "
            "referência interna do MongoDB não são retornados."
        ),
        "response_model": ExpenseOcrResponse,
        "responses": {
            401: UNAUTHORIZED,
            403: _error("Usuário sem tenant ou papel sem acesso.", "Perfil sem acesso ao OCR"),
            404: EXPENSE_NOT_FOUND,
            503: _error("Resultado vinculado indisponível.", "Resultado do OCR indisponível"),
        },
    },
    "correct_expense_ocr": {
        "summary": "Corrigir despesa em revisão após OCR",
        "description": (
            "Confirma valor, categoria e data finais de uma despesa em revisar e muda seu status "
            "para validado. Permitido ao colaborador dono da viagem ou ao Admin do tenant "
            "enquanto a viagem estiver aberta. Reavalia a política aplicável à data final, substituindo a avaliação "
            "de política anterior. Dados, resultado e autoria são gravados na mesma transação."
        ),
        "response_model": ExpenseResponse,
        "responses": {
            401: UNAUTHORIZED,
            403: _error("Usuário sem tenant ou papel sem acesso.", "Perfil sem acesso ao OCR"),
            404: EXPENSE_NOT_FOUND,
            409: _error("A viagem não está aberta ou a despesa não está em revisão.", "Despesa não está em revisão"),
            422: VALIDATION,
        },
    },
    "update_expense": {
        "summary": "Editar despesa",
        "description": "Só o dono, com a viagem aberta. A política é reavaliada.",
        "response_model": ExpenseResponse,
        "responses": {
            401: UNAUTHORIZED,
            403: TENANT_SUSPENDED,
            404: EXPENSE_NOT_FOUND,
            409: TRIP_CLOSED,
            422: VALIDATION,
        },
    },
    "delete_expense": {
        "summary": "Excluir despesa",
        "description": "Só o dono, com a viagem aberta. Remove também a nota do Object Storage.",
        "responses": {
            401: UNAUTHORIZED,
            403: TENANT_SUSPENDED,
            404: EXPENSE_NOT_FOUND,
            409: TRIP_CLOSED,
        },
    },
}
