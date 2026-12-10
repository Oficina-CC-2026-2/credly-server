import json

import pytest

from app.application.use_cases.ocr_extraction import ExtractReceiptOcrUseCase
from app.domain.entities.ocr_validation import CategoryOption, OcrStatus


class _MockLLMProvider:
    def __init__(self, response: str):
        self.model_name = "mock-llm"
        self._response = response
        self.last_prompt_input = ""

    def extract_json(self, system_prompt: str, sanitized_ocr_text: str) -> str:
        self.last_prompt_input = sanitized_ocr_text
        return self._response


CATEGORIES = [
    CategoryOption(id="cat-food-01", name="Alimentação"),
    CategoryOption(id="cat-transp-02", name="Transporte"),
]


def test_valid_extraction_maps_category_id_and_masks_cpf_before_llm():
    llm_response = json.dumps({
        "valor": "R$ 148,90",
        "data": "2026-11-08",
        "cnpj_emissor": "45.997.418/0001-53",
        "categoria_sugerida": "Alimentacao",
        "confianca_campos": {
            "valor": 0.98,
            "data": 0.95,
            "cnpj_emissor": 0.99,
            "categoria_sugerida": 0.90,
        },
    })
    provider = _MockLLMProvider(llm_response)
    use_case = ExtractReceiptOcrUseCase(llm_provider=provider)

    result = use_case.execute(
        raw_ocr_text="CNPJ 45.997.418/0001-53 EMISSAO 08/11/2026 CPF 529.982.247-25 TOTAL 148,90",
        available_categories=CATEGORIES,
        typed_amount=148.90,
    )

    assert "529.982.247-25" not in provider.last_prompt_input
    assert result.ocr_status == OcrStatus.VALIDADO.value
    assert result.amount == 148.90
    assert result.issuer_cnpj == "45997418000153"
    assert result.suggested_category_id == "cat-food-01"
    assert result.suggested_category_name == "Alimentação"


def test_invalid_cnpj_and_amount_divergence_force_review():
    llm_response = """```json
    {
      "valor": 100.00,
      "data": "2026-11-08",
      "cnpj_emissor": "45997418000150",
      "categoria_sugerida": "Alimentação",
      "confianca_campos": {"valor": 0.99, "data": 0.99, "cnpj_emissor": 0.99, "categoria_sugerida": 0.99}
    }
    ```"""
    use_case = ExtractReceiptOcrUseCase(llm_provider=_MockLLMProvider(llm_response))

    result = use_case.execute(
        raw_ocr_text="CNPJ 45.997.418/0001-50 EMISSAO 08/11/2026 TOTAL 100,00",
        available_categories=CATEGORIES,
        typed_amount=150.00,
    )

    assert result.ocr_status == OcrStatus.REVISAR.value
    assert "cnpj_invalido_digito_verificador" in result.alerts
    assert result.issuer_cnpj is None  # CNPJ que não fecha o dígito verificador não é aceito
    assert "divergencia_valor_digitado" in result.alerts


def test_broken_llm_json_falls_back_to_review_without_raising():
    use_case = ExtractReceiptOcrUseCase(
        llm_provider=_MockLLMProvider("não consegui extrair os dados")
    )

    result = use_case.execute(
        raw_ocr_text="texto ilegível",
        available_categories=CATEGORIES,
    )

    assert result.ocr_status == OcrStatus.REVISAR.value
    assert result.overall_confidence == 0.0
    assert "json_llm_invalido" in result.alerts


@pytest.mark.parametrize("payload", [
    {"confianca_campos": []},
    {"data": 20261108},
    {"cnpj_emissor": {"value": "invalido"}},
    {"categoria_sugerida": ["Alimentação"]},
])
def test_json_with_invalid_field_types_goes_to_review(payload):
    use_case = ExtractReceiptOcrUseCase(llm_provider=_MockLLMProvider(json.dumps(payload)))

    result = use_case.execute(raw_ocr_text="texto de teste", available_categories=CATEGORIES)

    assert result.ocr_status == OcrStatus.REVISAR.value
    assert result.overall_confidence == 0.0
    assert result.alerts == ["json_llm_invalido"]
