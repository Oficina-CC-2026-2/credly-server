import json
import math
import re
import time
from decimal import Decimal, InvalidOperation
from typing import Any, List, Optional, Protocol

from pydantic import BaseModel, ValidationError, field_validator

from app.domain.entities.ocr_validation import (
    CategoryOption,
    FieldConfidence,
    OcrExtractionResult,
    OcrStatus,
    validate_and_calibrate_extraction,
)
from app.domain.privacy import mask_personal_data, sanitize_json


class TransientLLMError(Exception):
    """Exceção para o worker da S5-01 acionar retry (timeout, HTTP 429 ou 5xx)."""


class LLMProvider(Protocol):
    model_name: str

    def extract_json(self, system_prompt: str, sanitized_ocr_text: str) -> str:
        ...


def _parse_amount_value(raw: Any) -> Optional[float]:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if math.isfinite(val) else None
    if isinstance(raw, str):
        cleaned = re.sub(r"[R$\s]", "", raw.strip())
        if not cleaned:
            return None
        if "," in cleaned and "." in cleaned:
            if cleaned.rfind(",") > cleaned.rfind("."):
                cleaned = cleaned.replace(".", "").replace(",", ".")
            else:
                cleaned = cleaned.replace(",", "")
        elif "," in cleaned:
            cleaned = cleaned.replace(",", ".")
        try:
            return float(Decimal(cleaned))
        except InvalidOperation:
            return None
    return None


class _LLMConfidenceSchema(BaseModel):
    valor: float = 0.0
    data: float = 0.0
    cnpj_emissor: float = 0.0
    categoria_sugerida: float = 0.0

    @field_validator("valor", "data", "cnpj_emissor", "categoria_sugerida", mode="before")
    @classmethod
    def _coerce_score(cls, v: Any) -> float:
        if v is None:
            return 0.0
        try:
            score = float(v)
        except (TypeError, ValueError):
            return 0.0
        return max(0.0, min(1.0, score)) if math.isfinite(score) else 0.0


class _LLMExtractionSchema(BaseModel):
    valor: Optional[float] = None
    data: Optional[str] = None
    cnpj_emissor: Optional[str] = None
    categoria_sugerida: Optional[str] = None
    confianca_campos: _LLMConfidenceSchema = _LLMConfidenceSchema()

    @field_validator("valor", mode="before")
    @classmethod
    def _coerce_valor(cls, v: Any) -> Optional[float]:
        return _parse_amount_value(v)


def build_system_prompt(available_categories: List[CategoryOption]) -> str:
    category_names = ", ".join(f'"{c.name}"' for c in sorted(available_categories, key=lambda c: c.name))
    return f"""Você é um especialista em extração estruturada de documentos fiscais e recibos brasileiros a partir de texto OCR ruidoso.
Responda EXCLUSIVAMENTE com um objeto JSON válido seguindo exatamente esta estrutura:
{{
  "valor": number | null,
  "data": "YYYY-MM-DD" | null,
  "cnpj_emissor": "14 dígitos numéricos" | null,
  "categoria_sugerida": uma entre [{category_names}],
  "confianca_campos": {{
    "valor": float entre 0.0 e 1.0,
    "data": float entre 0.0 e 1.0,
    "cnpj_emissor": float entre 0.0 e 1.0,
    "categoria_sugerida": float entre 0.0 e 1.0
  }}
}}

Regras:
1. Não invente dados: se ilegível ou ausente, retorne null e confiança abaixo de 0.5.
2. valor: extraia o total efetivamente pago (ignore subtotal, troco ou tributos aproximados).
3. data: priorize a data de emissão/compra no formato YYYY-MM-DD.
4. cnpj_emissor: apenas os 14 dígitos do estabelecimento emissor (ignore CPF do consumidor e chave de 44 dígitos).
5. categoria_sugerida: escolha obrigatoriamente uma opção da lista permitida."""


def strip_json_markdown(raw_response: str) -> str:
    text = raw_response.strip()
    match = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, flags=re.DOTALL)
    return match.group(1) if match else text


class ExtractReceiptOcrUseCase:
    def __init__(self, llm_provider: LLMProvider, confidence_threshold: float = 0.85):
        self.llm_provider = llm_provider
        self.confidence_threshold = confidence_threshold

    def execute(
        self,
        *,
        raw_ocr_text: str,
        available_categories: List[CategoryOption],
        typed_amount: Optional[float] = None,
    ) -> OcrExtractionResult:
        # S6-04 aplicada antes de enviar ao LLM ou armazenar
        sanitized_text = mask_personal_data(raw_ocr_text)
        prompt = build_system_prompt(available_categories)

        started_at = time.perf_counter()
        raw_response = self.llm_provider.extract_json(prompt, sanitized_text)
        latency_ms = int((time.perf_counter() - started_at) * 1000)

        try:
            raw_payload = json.loads(strip_json_markdown(raw_response))
            if not isinstance(raw_payload, dict):
                raise ValueError("Resposta do LLM não é um objeto JSON")
            parsed = _LLMExtractionSchema.model_validate(raw_payload)
        except (json.JSONDecodeError, ValidationError, ValueError):
            return OcrExtractionResult(
                amount=None,
                expense_date=None,
                issuer_cnpj=None,
                suggested_category_id=None,
                suggested_category_name=None,
                ocr_status=OcrStatus.REVISAR.value,
                overall_confidence=0.0,
                field_confidence=FieldConfidence(0.0, 0.0, 0.0, 0.0),
                alerts=["json_llm_invalido"],
                llm_model=self.llm_provider.model_name,
                latency_ms=latency_ms,
                sanitized_ocr_text=sanitized_text,
                sanitized_raw_json={"erro_parse": True},
            )

        return validate_and_calibrate_extraction(
            amount=parsed.valor,
            date_str=parsed.data,
            issuer_cnpj=parsed.cnpj_emissor,
            suggested_category=parsed.categoria_sugerida,
            field_confidence=FieldConfidence(
                amount=parsed.confianca_campos.valor,
                expense_date=parsed.confianca_campos.data,
                issuer_cnpj=parsed.confianca_campos.cnpj_emissor,
                category=parsed.confianca_campos.categoria_sugerida,
            ),
            available_categories=available_categories,
            sanitized_ocr_text=sanitized_text,
            sanitized_raw_json=sanitize_json(raw_payload),
            llm_model=self.llm_provider.model_name,
            latency_ms=latency_ms,
            typed_amount=typed_amount,
            confidence_threshold=self.confidence_threshold,
        )