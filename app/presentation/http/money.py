"""Valor monetário da API: decimal simples, positivo, até 14 dígitos e 2 casas."""
import re
from decimal import Decimal
from typing import Annotated, Any

from pydantic import BeforeValidator, Field

_PLAIN_DECIMAL = re.compile(r"[0-9]+(\.[0-9]+)?")


def _plain_decimal_only(value: Any) -> Any:
    """Texto só aceita dígitos com ponto decimal opcional.

    O ``Decimal`` do Python (e do pydantic) também lê "1e3", "1_000", " 5 ", "+5",
    "Infinity" e "NaN", que o contrato (string numérica com ponto) não prevê. Números
    JSON (int/float) e ``Decimal`` seguem para a validação normal.
    """
    if isinstance(value, str) and _PLAIN_DECIMAL.fullmatch(value) is None:
        raise ValueError("Informe o valor como número decimal com ponto, ex.: 120.50")
    return value


Money = Annotated[
    Decimal,
    BeforeValidator(_plain_decimal_only),
    Field(gt=0, max_digits=14, decimal_places=2),
]
