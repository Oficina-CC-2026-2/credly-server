from datetime import date
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.db.postgres.models import PolicyRuleType


Money = Annotated[Decimal, Field(gt=0, max_digits=14, decimal_places=2)]
PolicyName = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=200),
]


class PolicyCreate(BaseModel):
    nome: PolicyName
    versao: int = Field(default=1, gt=0)
    vigente_desde: date
    ativa: bool = False


class PatchModel(BaseModel):
    @model_validator(mode="before")
    @classmethod
    def reject_null_and_empty_patch(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        if not data:
            raise ValueError("Informe ao menos um campo para atualização")
        null_fields = sorted(key for key, value in data.items() if value is None)
        if null_fields:
            raise ValueError(
                f"Campos de atualização não aceitam null: {', '.join(null_fields)}"
            )
        return data


class PolicyUpdate(PatchModel):
    nome: PolicyName | None = None
    versao: int | None = Field(default=None, gt=0)
    vigente_desde: date | None = None
    ativa: bool | None = None


class PolicyResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    tenant_id: UUID
    nome: str
    versao: int
    vigente_desde: date
    ativa: bool


class RuleCreate(BaseModel):
    """Create a category rule using the same invariants as the policy engine."""

    category_id: UUID
    tipo: PolicyRuleType
    valor: Money | None = None
    unidade: Literal["BRL"] = "BRL"

    @model_validator(mode="after")
    def validate_value_for_type(self):
        if self.tipo == PolicyRuleType.categoria_nao_reembolsavel:
            if self.valor is not None:
                raise ValueError("categoria não reembolsável não aceita valor")
        elif self.valor is None:
            raise ValueError("esta regra exige um valor positivo")
        return self


class RuleUpdate(PatchModel):
    category_id: UUID | None = None
    tipo: PolicyRuleType | None = None
    valor: Money | None = None
    unidade: Literal["BRL"] | None = None


class RuleResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    policy_id: UUID
    category_id: UUID
    tipo: PolicyRuleType
    valor: Decimal | None
    unidade: str


class SimulationRequest(BaseModel):
    """Despesa hipotética do simulador (S3-15); contrato do credly-web."""

    model_config = ConfigDict(extra="forbid")

    category_id: UUID
    amount: Money
    expense_date: date
    has_receipt: bool = False
    description: Annotated[
        str, StringConstraints(strip_whitespace=True, max_length=500)
    ] | None = None


class AppliedRuleResponse(BaseModel):
    """Regra da categoria da despesa e o que ela decidiu na simulação."""

    id: str = Field(description="Id da regra na política; sintético só se a regra não tiver id.")
    label: str
    outcome: Literal["Aprovada", "Alerta", "Violada"]


class SimulationResponse(BaseModel):
    status: Literal["conforme", "alerta", "violacao"]
    reasons: list[str]
    warnings: list[str] = Field(
        default=[], description="Motivos das regras que geraram alerta."
    )
    violations: list[str] = Field(
        default=[], description="Motivos das regras violadas."
    )
    applied_rules: list[AppliedRuleResponse] = Field(
        default=[],
        description="Todas as regras da categoria da despesa avaliadas, com o desfecho de cada uma.",
    )
    persisted: Literal[False] = False
