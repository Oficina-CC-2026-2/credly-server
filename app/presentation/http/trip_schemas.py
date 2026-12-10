"""Contrato HTTP do épico Viagens & Despesas (S4-09).

Schemas Pydantic com exemplos e a documentação OpenAPI de cada rota das
histórias S4-02 a S4-06. As rotas usam ``ENDPOINT_DOCS`` no decorator para
que o Swagger mostre o mesmo resumo, exemplos e códigos de erro combinados
com o time mobile, por exemplo::

    @router.post("", status_code=201, **ENDPOINT_DOCS["create_trip"])
"""
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints, model_validator

from app.db.postgres.models import ReceiptOcrStatus, TripStatus
from app.domain.cnpj import is_valid_cnpj, normalize_cnpj
from app.modules.expenses.ocr import OcrExtraction
from app.presentation.http.auth import ErrorResponse
from app.presentation.http.money import Money


City = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=150)]
ObjectKey = Annotated[str, StringConstraints(min_length=1, max_length=1024)]


def _issuer_cnpj_digits(value: Any) -> Any:
    """Aceita com ou sem pontuação e guarda só os 14 dígitos, com o dígito verificador conferido."""
    if isinstance(value, str):
        digits = normalize_cnpj(value)
        if not is_valid_cnpj(digits):
            raise ValueError("CNPJ do emitente inválido (14 dígitos com dígito verificador correto)")
        return digits
    return value


IssuerCnpj = Annotated[
    str,
    BeforeValidator(_issuer_cnpj_digits),
    StringConstraints(pattern=r"^\d{14}$"),
]
ISSUER_CNPJ_DESCRIPTION = (
    "CNPJ do emitente digitado (com ou sem pontuação; vai para a exportação contábil). Quando a "
    "nota é lida e o CNPJ lido é outro, a despesa ganha o alerta `divergencia_cnpj` para o aprovador; "
    "o digitado prevalece na exportação."
)
PolicyStatus = Literal["conforme", "alerta", "violacao"]


class ExpenseStatus(str, Enum):
    """Estados que a API realmente persiste e devolve para uma despesa."""

    registrada = "registrada"
    processando = "processando"
    validado = "validado"
    revisar = "revisar"
    revisao_aprovador = "revisao_aprovador"
    aprovada = "aprovada"
    rejeitada = "rejeitada"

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
        "idempotency_key": "7c9e6679-7425-40de-944b-e07fc1f90ae7",
    }]})

    origin_city: City
    start_date: date
    idempotency_key: UUID | None = Field(
        default=None,
        description="UUID gerado pelo app uma única vez por viagem pendente na fila offline e "
        "reutilizado em toda repetição do envio. Repetir a mesma chave, com os mesmos dados, "
        "devolve a viagem já criada (`200` + `Idempotency-Replayed: true`) em vez de abrir "
        "outra; a mesma chave com outros dados é `409`. Sem a chave, cada `POST` cria uma viagem.",
    )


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
    issuer_cnpj: IssuerCnpj | None = Field(default=None, description=ISSUER_CNPJ_DESCRIPTION)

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
    issuer_cnpj: IssuerCnpj | None = Field(default=None, description=ISSUER_CNPJ_DESCRIPTION)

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
    issuer_cnpj: IssuerCnpj | None = Field(
        default=None,
        description=ISSUER_CNPJ_DESCRIPTION + " Omitido: mantém o que a despesa já tem.",
    )


class ExpenseValues(BaseModel):
    """Valores de uma despesa num instante (antes ou depois de uma correção)."""

    amount: Decimal
    category_id: UUID
    category_name: str | None = None
    expense_date: date


class ExpenseCorrectionResponse(BaseModel):
    """Uma correção manual: quem corrigiu, quando e os valores antes e depois."""

    corrected_by: DecidedBy
    corrected_at: datetime
    before: ExpenseValues
    after: ExpenseValues


class RiskAlert(BaseModel):
    """Sinal de risco para o aprovador. `code` é estável (o app escolhe ícone e cor por ele)."""

    code: str
    severity: Literal["bloqueante", "informativo"] = Field(
        default="bloqueante",
        description="`bloqueante`: exige decisão do aprovador por despesa e tira a viagem do lote "
        "automático. `informativo`: só informa (ex.: `sem_comprovante`, quando a política não "
        "exige nota para o valor).",
    )
    message: str = Field(description="Texto pronto, em português, para exibir ao aprovador.")
    details: dict[str, Any] = Field(
        default_factory=dict,
        description="Valores que geraram o alerta (`declared`/`read`) ou, nos alertas de "
        "duplicidade, `matches`: as outras despesas (`expense_id`, `trip_id`, `amount` e "
        "`expense_date` no momento da detecção).",
    )


class ExpenseOcrEvidence(BaseModel):
    """O que a leitura da nota (OCR ou SEFAZ) encontrou, para comparar com o declarado."""

    source: Literal["ocr", "sefaz"] | None = None
    amount: Decimal | None = None
    category_id: UUID | None = None
    category_name: str | None = None
    expense_date: date | None = None
    issuer_cnpj: str | None = None
    confidence: Decimal | None = None
    nfce_access_key: str | None = None


class ExpenseAntifraudResponse(BaseModel):
    """Bloco antifraude da despesa. Só `admin` e `financeiro` o recebem; o colaborador vê `null`."""

    requires_approver_review: bool = Field(
        description="A despesa ainda não foi decidida e tem correção manual ou alerta de risco: "
        "o aprovador precisa decidir por ela (aprovar ou rejeitar a despesa)."
    )
    risk_alerts: list[RiskAlert]
    ocr: ExpenseOcrEvidence | None = Field(
        description="Leitura da nota; `null` enquanto o OCR não terminou ou sem nota."
    )
    corrections: list[ExpenseCorrectionResponse] = Field(
        description="Correções manuais, da mais antiga para a mais recente."
    )


class TripAntifraudSummary(BaseModel):
    """Resumo dos sinais de risco das despesas da viagem."""

    requires_approver_review: bool = Field(
        description="Há despesa a decidir com correção manual ou alerta de risco."
    )
    expenses_to_review: int = Field(ge=0)
    corrected_expenses: int = Field(ge=0)
    risk_alert_count: int = Field(
        ge=0, description="Alertas bloqueantes. Os informativos ficam em `informational_alert_count`."
    )
    informational_alert_count: int = Field(
        default=0, ge=0, description="Alertas informativos (ex.: despesa sem comprovante não exigido)."
    )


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
        "antifraud": {
            "requires_approver_review": True,
            "risk_alerts": [{
                "code": "divergencia_valor",
                "message": "Valor declarado (R$ 120,00) difere do valor lido na nota (R$ 12,00)",
                "details": {"declared": "120.00", "read": "12.00", "source": "ocr"},
            }],
            "ocr": {
                "source": "ocr",
                "amount": "12.00",
                "category_id": FOOD_ID,
                "category_name": "Alimentação",
                "expense_date": "2026-10-21",
                "issuer_cnpj": "11222333000181",
                "confidence": "0.6100",
                "nfce_access_key": None,
            },
            "corrections": [{
                "corrected_by": {"id": USER_ID, "name": "Ana Souza"},
                "corrected_at": "2026-10-22T14:03:11-03:00",
                "before": {
                    "amount": "12.00", "category_id": FOOD_ID,
                    "category_name": "Alimentação", "expense_date": "2026-10-21",
                },
                "after": {
                    "amount": "120.00", "category_id": FOOD_ID,
                    "category_name": "Alimentação", "expense_date": "2026-10-21",
                },
            }],
        },
    }]})

    id: UUID
    trip_id: UUID
    category_id: UUID
    amount: Decimal
    expense_date: date
    status: ExpenseStatus
    policy_status: PolicyStatus | None
    policy_reasons: list[str]
    issuer_cnpj: str | None = Field(
        default=None,
        description="CNPJ do emitente que a exportação contábil usa (14 dígitos): o digitado ou, "
        "na falta dele, o lido na nota.",
    )
    ocr_status: ReceiptOcrStatus | None = Field(
        default=None,
        description="Cópia de receipt.ocr_status na raiz, lida pelo app mobile; null sem nota.",
    )
    receipt: ReceiptResponse | None
    idempotency_key: UUID | None = None
    antifraud: ExpenseAntifraudResponse | None = Field(
        default=None,
        description="Sinais antifraude; só vai para `admin` e `financeiro` (null para o colaborador).",
    )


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
    status: ExpenseStatus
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
    antifraud: TripAntifraudSummary | None = Field(
        default=None,
        description="Resumo dos sinais de risco; só vai para `admin` e `financeiro`.",
    )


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
    antifraud: TripAntifraudSummary = Field(
        description="Sinais de risco da viagem. Viagem com `requires_approver_review`, despesa "
        "corrigida ou alerta de risco nunca entra na aprovação em lote."
    )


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
        "description": "Cria a viagem com status `aberta`; tenant_id e user_id vêm do token.\n\n"
        "**Idempotência (fila offline do app).** `idempotency_key` (UUID) é opcional. O app gera "
        "a chave uma vez por viagem pendente e a reutiliza em toda repetição, inclusive depois de "
        "perder a resposta. Primeira vez: `201`. Repetição da mesma chave pelo mesmo colaborador "
        "do mesmo tenant: `200` com o cabeçalho `Idempotency-Replayed: true` e a viagem já "
        "criada, no estado atual (se ela já foi encerrada ou decidida, vem assim), sem abrir outra; "
        "vale também para dois envios simultâneos (um recebe `201`, o outro `200` com a mesma "
        "viagem). A chave é por colaborador: outro colaborador, ou outro tenant, com a mesma "
        "chave cria a própria viagem e nunca recebe a de ninguém. A mesma chave com outra "
        "`origin_city` ou `start_date` é recusada com `409` (a chave pertence a outra viagem): "
        "o app deve gerar uma chave nova. Sem `idempotency_key`, cada `POST` cria uma viagem. "
        "Chave que não é UUID: `422`. Contrato completo para o app em `docs/idempotencia-offline.md`.",
        "response_model": TripResponse,
        "responses": {
            200: {
                "model": TripResponse,
                "description": "Repetição da mesma `idempotency_key`: devolve a viagem já criada "
                "(estado atual), sem abrir outra.",
                "headers": {
                    "Idempotency-Replayed": {
                        "description": "Sempre `true` neste caso; ausente no `201`.",
                        "schema": {"type": "string", "enum": ["true"]},
                    }
                },
            },
            401: UNAUTHORIZED,
            403: TENANT_SUSPENDED,
            409: _error(
                "A `idempotency_key` já foi usada por este colaborador numa viagem com outra "
                "cidade de origem ou data de início.",
                "Chave de idempotência já usada com outros dados",
            ),
            422: VALIDATION,
        },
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
        "próprias; Admin e Financeiro leem qualquer viagem do tenant. Para Admin e Financeiro "
        "cada despesa traz o bloco `antifraud` (leitura da nota, alertas de risco, correções "
        "manuais com valores antes e depois) e a viagem traz o resumo `antifraud`; o "
        "colaborador recebe `null` nesses campos.",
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
        "com object_key, cria a nota com ocr_status `pendente`. A data não pode ser anterior "
        "ao início da viagem nem posterior a hoje (fuso de São Paulo): `422`. O servidor lê "
        "o arquivo da nota no armazenamento e calcula o SHA-256; o mesmo arquivo já anexado a "
        "outra despesa da empresa (qualquer viagem ou colaborador) é recusado com `409 "
        "Comprovante duplicado`. Repetir a mesma `idempotency_key` devolve a despesa já criada "
        "(`200`), nunca `409` de duplicidade. Arquivo ausente no armazenamento: `422`; "
        "armazenamento fora do ar: `503`.",
        "response_model": ExpenseResponse,
        "responses": {
            401: UNAUTHORIZED,
            403: TENANT_SUSPENDED,
            404: TRIP_NOT_FOUND,
            409: _error(
                "A viagem está encerrada (\"Viagem encerrada\"), a nota já está vinculada a "
                "outra despesa (\"Comprovante já vinculado a outra despesa\") ou o mesmo "
                "arquivo já foi usado em outra despesa da empresa (\"Comprovante duplicado\").",
                "Viagem encerrada",
            ),
            422: VALIDATION,
            503: _error("Armazenamento de notas indisponível.", "Armazenamento de notas indisponível"),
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
            "Confirma valor, categoria e data finais de uma despesa em revisar. Correção do "
            "colaborador nunca valida sozinha: o status vai para `revisao_aprovador` e o gestor "
            "decide (aprovar ou rejeitar a despesa). Só a correção feita por Admin muda o status "
            "para validado. Em ambos os casos a correção fica registrada (quem, quando, valores "
            "antes e depois) e as divergências com a leitura da nota são recalculadas. Permitido "
            "ao colaborador dono da viagem ou ao Admin do tenant enquanto a viagem estiver "
            "aberta; a data não pode ser futura (`422`). Reavalia a política aplicável à data "
            "final. Dados, correção e autoria são gravados na mesma transação."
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
        "description": "Só o dono, com a viagem aberta. A política é reavaliada. Mudar valor, "
        "categoria ou data de uma despesa já lida pelo OCR/SEFAZ é uma correção: fica registrada, "
        "o status vai para `revisao_aprovador` e nunca volta a `validado` sozinho. Uma "
        "`expense_date` nova não pode ser futura (`422`). Trocar a `object_key` refaz a leitura "
        "da nota, descarta os alertas da nota anterior e recusa (`409 Comprovante duplicado`) "
        "um arquivo já usado em outra despesa da empresa.",
        "response_model": ExpenseResponse,
        "responses": {
            401: UNAUTHORIZED,
            403: TENANT_SUSPENDED,
            404: EXPENSE_NOT_FOUND,
            409: _error(
                "A viagem está encerrada (\"Viagem encerrada\"), a nota já está vinculada a "
                "outra despesa (\"Comprovante já vinculado a outra despesa\") ou o mesmo "
                "arquivo já foi usado em outra despesa da empresa (\"Comprovante duplicado\").",
                "Viagem encerrada",
            ),
            422: VALIDATION,
            503: _error("Armazenamento de notas indisponível.", "Armazenamento de notas indisponível"),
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
