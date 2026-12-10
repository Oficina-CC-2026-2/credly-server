from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from enum import Enum
import re
from typing import Any, Dict, List, Optional, Sequence
import unicodedata

from app.domain.clock import today_sao_paulo


class OcrStatus(str, Enum):
    PENDENTE = "pendente"
    PROCESSANDO = "processando"
    VALIDADO = "validado"
    REVISAR = "revisar"
    ERRO = "erro"


@dataclass(frozen=True)
class CategoryOption:
    id: str
    name: str


@dataclass
class FieldConfidence:
    amount: float
    expense_date: float
    issuer_cnpj: float
    category: float


@dataclass
class OcrExtractionResult:
    """Contrato devolvido pela S5-02 para a S5-03 persistir e a S5-06 revalidar."""
    amount: Optional[float]
    expense_date: Optional[date]
    issuer_cnpj: Optional[str]
    suggested_category_id: Optional[str]
    suggested_category_name: Optional[str]
    ocr_status: str
    overall_confidence: float
    field_confidence: FieldConfidence
    alerts: List[str]
    llm_model: str
    latency_ms: int
    sanitized_ocr_text: str
    sanitized_raw_json: Dict[str, Any]


def is_valid_cnpj(cnpj: str) -> bool:
    digits = re.sub(r"\D", "", cnpj)
    if len(digits) != 14 or len(set(digits)) == 1:
        return False

    def _calc_dv(base: str, weights: List[int]) -> int:
        remainder = sum(int(d) * w for d, w in zip(base, weights)) % 11
        return 0 if remainder < 2 else 11 - remainder

    dv1 = _calc_dv(digits[:12], [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2])
    if int(digits[12]) != dv1:
        return False

    dv2 = _calc_dv(digits[:13], [6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2])
    return int(digits[13]) == dv2


def parse_flexible_date(value: Optional[str]) -> Optional[date]:
    if not value:
        return None
    cleaned = value.strip()
    try:
        return date.fromisoformat(cleaned[:10])
    except ValueError:
        match = re.match(r"^(\d{2})/(\d{2})/(\d{4})$", cleaned)
        if match:
            day, month, year = map(int, match.groups())
            try:
                return date(year, month, day)
            except ValueError:
                return None
    return None


def _normalize_label(text: str) -> str:
    normalized = unicodedata.normalize("NFKD", text.strip().lower())
    return "".join(ch for ch in normalized if not unicodedata.combining(ch))


def _clamp_score(score: float) -> float:
    return max(0.0, min(1.0, float(score)))


def validate_and_calibrate_extraction(
    *,
    amount: Optional[float],
    date_str: Optional[str],
    issuer_cnpj: Optional[str],
    suggested_category: Optional[str],
    field_confidence: FieldConfidence,
    available_categories: List[CategoryOption],
    sanitized_ocr_text: str,
    sanitized_raw_json: Dict[str, Any],
    llm_model: str,
    latency_ms: int,
    typed_amount: Optional[float] = None,
    confidence_threshold: float = 0.85,
    extra_alerts: Sequence[str] = (),
) -> OcrExtractionResult:
    # ``extra_alerts``: alertas já detectados antes da validação (valor que não está no texto do
    # OCR, texto com instruções ao modelo, campos fora do esquema).
    alerts: List[str] = list(extra_alerts)
    confidence = FieldConfidence(
        amount=_clamp_score(field_confidence.amount),
        expense_date=_clamp_score(field_confidence.expense_date),
        issuer_cnpj=_clamp_score(field_confidence.issuer_cnpj),
        category=_clamp_score(field_confidence.category),
    )

    # 1. Validação do valor com precisão decimal e cruzamento com o valor digitado na Sprint 4
    amount_float: Optional[float] = None
    amount_dec: Optional[Decimal] = None
    if amount is None or amount <= 0:
        alerts.append("valor_ausente_ou_zerado")
        confidence.amount = min(confidence.amount, 0.20)
    else:
        try:
            amount_dec = Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            amount_float = float(amount_dec)
        except InvalidOperation:
            alerts.append("valor_invalido")
            confidence.amount = 0.0

    if amount_dec is not None and typed_amount is not None:
        typed_dec = Decimal(str(typed_amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if abs(amount_dec - typed_dec) > Decimal("0.05"):
            alerts.append("divergencia_valor_digitado")
            confidence.amount = min(confidence.amount, 0.60)

    # 2. Validação da data de emissão
    parsed_date = parse_flexible_date(date_str)
    if date_str and parsed_date is None:
        alerts.append("data_formato_invalido")
        confidence.expense_date = min(confidence.expense_date, 0.20)
    elif parsed_date is None:
        alerts.append("data_ausente")
        confidence.expense_date = 0.0
    elif parsed_date > today_sao_paulo():
        alerts.append("data_no_futuro")
        confidence.expense_date = min(confidence.expense_date, 0.40)

    # 3. Validação do CNPJ emissor (módulo 11)
    # CNPJ que não fecha o dígito verificador não é aceito: campo vazio, com alerta (como o valor).
    clean_cnpj = re.sub(r"\D", "", issuer_cnpj) if issuer_cnpj else None
    if clean_cnpj:
        if not is_valid_cnpj(clean_cnpj):
            alerts.append("cnpj_invalido_digito_verificador")
            confidence.issuer_cnpj = 0.0
            clean_cnpj = None
    else:
        alerts.append("cnpj_ausente")
        confidence.issuer_cnpj = 0.0

    # 4. Mapeamento da categoria sugerida para o category_id do catálogo do tenant
    lookup: Dict[str, CategoryOption] = {}
    for cat in available_categories:
        lookup[_normalize_label(cat.name)] = cat
        lookup[_normalize_label(cat.id)] = cat

    matched_category = lookup.get(_normalize_label(suggested_category)) if suggested_category else None
    if matched_category is None:
        alerts.append("categoria_fora_do_catalogo")
        confidence.category = 0.0
        suggested_category_id = None
        suggested_category_name = None
    else:
        suggested_category_id = matched_category.id
        suggested_category_name = matched_category.name

    # 5. Média ponderada e decisão de status para o Receipt (validado vs revisar)
    overall_confidence = round(
        (confidence.amount * 0.35)
        + (confidence.issuer_cnpj * 0.30)
        + (confidence.expense_date * 0.20)
        + (confidence.category * 0.15),
        2,
    )

    critical_alerts = {
        "valor_ausente_ou_zerado",
        "valor_invalido",
        "divergencia_valor_digitado",
        "cnpj_invalido_digito_verificador",
        "categoria_fora_do_catalogo",
        "valor_nao_encontrado_no_texto",
        "cnpj_nao_encontrado_no_texto",
        "data_nao_encontrada_no_texto",
        "possivel_injecao_prompt",
    }
    needs_review = overall_confidence < confidence_threshold or bool(critical_alerts & set(alerts))
    status = OcrStatus.REVISAR.value if needs_review else OcrStatus.VALIDADO.value

    return OcrExtractionResult(
        amount=amount_float,
        expense_date=parsed_date,
        issuer_cnpj=clean_cnpj,
        suggested_category_id=suggested_category_id,
        suggested_category_name=suggested_category_name,
        ocr_status=status,
        overall_confidence=overall_confidence,
        field_confidence=confidence,
        alerts=alerts,
        llm_model=llm_model,
        latency_ms=latency_ms,
        sanitized_ocr_text=sanitized_ocr_text,
        sanitized_raw_json=sanitized_raw_json,
    )