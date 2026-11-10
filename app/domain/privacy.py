import re
from typing import Any

_SENSITIVE_KEYS = {
    "cpf",
    "chave_pix",
    "pix_key",
    "password",
    "senha",
    "token",
    "authorization",
}


def is_valid_cpf(digits: str) -> bool:
    if len(digits) != 11 or len(set(digits)) == 1:
        return False
    for i in (9, 10):
        total = sum(int(digits[idx]) * ((i + 1) - idx) for idx in range(i))
        dv = (total * 10) % 11
        dv = 0 if dv == 10 else dv
        if int(digits[i]) != dv:
            return False
    return True


def mask_personal_data(text: str) -> str:
    """Mascara CPFs no texto OCR sem corromper CNPJs (14 dígitos) nem chaves NF-e (44)."""
    if not text:
        return text

    # 1. CPF com pontuação explícita (000.000.000-00)
    masked = re.sub(
        r"(?<!\d)\d{3}\.\d{3}\.\d{3}-\d{2}(?!\d)",
        "[CPF_OCULTO]",
        text,
    )

    # 2. CPF precedido de rótulo (cobre ruído de OCR onde um dígito falharia no módulo 11)
    masked = re.sub(
        r"(?i)(cpf\b[^0-9\n]{0,35})(?<!\d)\d{3}[\s.,-]?\d{3}[\s.,-]?\d{3}[\s./-]?\d{2}(?!\d)",
        r"\1[CPF_OCULTO]",
        masked,
    )

    # 3. Sequência isolada de 11 dígitos: só mascara se for CPF válido matematicamente
    def _mask_if_cpf(match: re.Match[str]) -> str:
        seq = match.group(0)
        return "[CPF_OCULTO]" if is_valid_cpf(seq) else seq

    return re.sub(r"(?<!\d)\d{11}(?!\d)", _mask_if_cpf, masked)


def sanitize_json(obj: Any) -> Any:
    """Remove CPFs e campos sensíveis de dicionários/listas antes de gravar ou registar logs."""
    if isinstance(obj, str):
        return mask_personal_data(obj)
    if isinstance(obj, list):
        return [sanitize_json(item) for item in obj]
    if isinstance(obj, dict):
        clean: dict[Any, Any] = {}
        for key, value in obj.items():
            key_lower = str(key).lower()
            if key_lower in _SENSITIVE_KEYS:
                clean[key] = "[OCULTO]"
            elif "cnpj" in key_lower:
                clean[key] = value
            else:
                clean[key] = sanitize_json(value)
        return clean
    return obj