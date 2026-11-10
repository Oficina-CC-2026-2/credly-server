import logging

from app.domain.privacy import mask_personal_data, sanitize_json
from app.infrastructure.services.lgpd_logging import LGPDLogFilter


def test_mask_cpf_preserves_cnpj_with_label_and_nfe_key():
    text = (
        "SUPERMERCADO MODELO CPF/CNPJ: 45.997.418/0001-53\n"
        "CONSUMIDOR CPF 529.982.247-25\n"
        "CHAVE ACESSO 53261145997418000153650010001234561000123456\n"
        "DOC SEM PONTOS 52998224725"
    )
    cleaned = mask_personal_data(text)

    assert "529.982.247-25" not in cleaned
    assert "52998224725" not in cleaned
    assert "45.997.418/0001-53" in cleaned
    assert "53261145997418000153650010001234561000123456" in cleaned


def test_sanitize_json_preserves_cnpj_and_hides_personal_fields():
    raw = {
        "cnpj_emissor": "45997418000153",
        "cpf": "52998224725",
        "chave_pix": "usuario@email.com",
        "observacao": "Cliente CPF 529.982.247-25",
    }
    cleaned = sanitize_json(raw)

    assert cleaned["cnpj_emissor"] == "45997418000153"
    assert cleaned["cpf"] == "[OCULTO]"
    assert cleaned["chave_pix"] == "[OCULTO]"
    assert "529.982.247-25" not in cleaned["observacao"]


def test_lgpd_log_filter_strips_cpf_from_logs(caplog):
    logger = logging.getLogger("credly.test_lgpd")
    caplog.handler.addFilter(LGPDLogFilter())

    with caplog.at_level(logging.INFO, logger="credly.test_lgpd"):
        logger.info("Falha ao processar nota do CPF %s", "529.982.247-25")

    assert "529.982.247-25" not in caplog.text
    assert "[CPF_OCULTO]" in caplog.text