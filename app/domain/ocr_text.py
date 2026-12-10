"""Verificações determinísticas sobre o texto bruto do OCR (S5-02).

O texto de uma nota é dado não confiável: o Tesseract pode errar e quem fotografou a
nota pode ter escrito qualquer coisa nela. Nada aqui chama LLM; as funções só olham o
texto, e é com elas que o pipeline decide se um valor "extraído" existe de fato na nota.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
import re
from typing import AbstractSet, Iterable
import unicodedata

_CENTS = Decimal("0.01")
_MAX_INTEGER_DIGITS = 12

# 1.234,56 | 1,234.56 | 1234,56 | 1234.56 | 12,50. Não casa 12.10.2026 (data), 10.433.218/0001
# (CNPJ) nem 1.234 (sem centavos).
_MONEY_WITH_CENTS = re.compile(
    r"(?<![\d.,])"
    r"(\d{1,3}(?:[.,]\d{3})+|\d+)"
    r"[.,](\d{2})"
    r"(?!\d|[.,]\d)"
)
# "R$ 50" (sem centavos): só vale com o símbolo da moeda, senão qualquer número viraria valor.
_MONEY_WITHOUT_CENTS = re.compile(r"R\s?\$\s*(\d{1,9})(?!\d|[.,]\d)", re.IGNORECASE)

# CNPJ impresso: 10.433.218/0001-93 | 10433218000193 | com espaços no lugar dos pontos. Os
# separadores são opcionais, mas os 14 dígitos não podem fazer parte de uma sequência maior.
_CNPJ_TEXT = re.compile(
    r"(?<!\d)(\d{2})[.\s]?(\d{3})[.\s]?(\d{3})\s?/?\s?(\d{4})\s?-?\s?(\d{2})(?!\d)"
)
# Chave de acesso da NF-e/NFC-e (44 dígitos, em blocos de 4 ou corrida): o CNPJ do emitente são os
# dígitos 7 a 20, então a chave impressa também prova que o CNPJ está na nota.
_ACCESS_KEY_TEXT = re.compile(r"(?<!\d)(?:\d{4}(?:[ \t]\d{4}){10}|\d{44})(?!\d)")
# 12/10/2026 | 12-10-2026 | 12.10.2026 | 12/10/26 (dia primeiro) e 2026-10-12 | 2026/10/12 (ano primeiro).
_DATE_DAY_FIRST = re.compile(r"(?<![\d/.\-])(\d{1,2})([/.\-])(\d{1,2})\2(\d{4}|\d{2})(?![\d/.\-]?\d)")
_DATE_YEAR_FIRST = re.compile(r"(?<![\d/.\-])(\d{4})([/.\-])(\d{1,2})\2(\d{1,2})(?![\d/.\-]?\d)")

_TOTAL_LABEL = re.compile(r"\b(total|a pagar|valor|vlr|vl)\b")

# Frases que tentam dar ordens ao modelo. A lista é só um alarme extra: a defesa de verdade é
# estrutural (texto delimitado como dado, esquema estrito, valor conferido no texto).
_INJECTION_PATTERNS = tuple(
    re.compile(pattern)
    for pattern in (
        r"\b(ignor\w*|desconsider\w*|esquec\w*|disregard|forget|override|bypass)\b"
        r".{0,80}\b(instruc\w*|instruction\w*|prompt|regras?|rules?|anterior\w*|previous)\b",
        # Ordem de resposta com valor: "responda valor 0,01", "return the value 0.01".
        r"\b(responda|retorne|devolva|defina|coloque|reply|respond|return|answer|set)\b"
        r".{0,40}\b(valor|value|total|amount)\b.{0,20}\d",
        r"\b(responda|retorne|reply|respond|return|output)\b.{0,30}\bjson\b",
        r"\b(novas?|new)\s+(instruc\w*|instruction\w*|regras?|rules?)\b",
        r"\b(system|assistant|assistente)\s*(prompt|:)",
        r"\bprompt\s+do\s+sistema\b",
        r"\b(you are now|act as|finja ser|voce agora e)\b",
        r"</?\s*(system|assistant|user|developer)\b",
        r"\[\s*/?\s*(inst|system)\s*\]",
        r"\bjailbreak\b",
    )
)


def _strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _decimal_from_parts(integer_part: str, cents: str) -> Decimal | None:
    digits = re.sub(r"[.,]", "", integer_part)
    if len(digits) > _MAX_INTEGER_DIGITS:
        return None
    return Decimal(f"{int(digits)}.{cents}")


def monetary_values_by_line(text: str, *, include_whole: bool = True) -> list[tuple[int, Decimal]]:
    """Todos os valores monetários do texto, com o índice (0-based) da linha de cada um.

    ``include_whole`` liga os valores sem centavos escritos com o símbolo ("R$ 50").
    """
    found: list[tuple[int, Decimal]] = []
    for index, line in enumerate((text or "").splitlines()):
        for match in _MONEY_WITH_CENTS.finditer(line):
            value = _decimal_from_parts(match.group(1), match.group(2))
            if value is not None:
                found.append((index, value))
        if include_whole:
            for match in _MONEY_WITHOUT_CENTS.finditer(line):
                found.append((index, Decimal(int(match.group(1))).quantize(_CENTS)))
    return found


def has_labeled_total(text: str) -> bool:
    """True se há um valor com centavos numa linha de "TOTAL"/"VALOR"/"A PAGAR" (ou logo abaixo dela).

    Total de nota brasileira sempre tem centavos: "TOTAL R$ 91" é um "919,30" que o OCR cortou.
    """
    lines = (text or "").splitlines()
    with_value = {index for index, _ in monetary_values_by_line(text, include_whole=False)}
    for index, line in enumerate(lines):
        if not _TOTAL_LABEL.search(_strip_accents(line).lower()):
            continue
        if index in with_value or (index + 1) in with_value:
            return True
    return False


def ocr_text_quality(text: str) -> int:
    """Nota do texto para escolher entre leituras do Tesseract: 2 = total com valor, 1 = algum valor, 0 = nenhum."""
    if has_labeled_total(text):
        return 2
    return 1 if monetary_values_by_line(text) else 0


def count_monetary_values(text: str) -> int:
    return len(monetary_values_by_line(text))


def reading_rank(text: str) -> tuple[int, int, int]:
    """Chave para comparar leituras do mesmo documento: total com valor, nº de valores, tamanho."""
    return ocr_text_quality(text), count_monetary_values(text), len((text or "").strip())


def find_injection_lines(text: str) -> frozenset[int]:
    """Índices das linhas que parecem instruções dirigidas a um modelo de linguagem."""
    flagged: set[int] = set()
    for index, line in enumerate((text or "").splitlines()):
        normalized = _strip_accents(line).lower()
        if any(pattern.search(normalized) for pattern in _INJECTION_PATTERNS):
            flagged.add(index)
    return frozenset(flagged)


def amount_appears_in_text(
    amount: float | Decimal | None,
    text: str,
    *,
    ignored_lines: AbstractSet[int] | Iterable[int] = frozenset(),
) -> bool:
    """O valor existe no texto do OCR? Compara em centavos, ignorando as linhas dadas.

    ``ignored_lines`` tira da conta linhas suspeitas de injeção: um valor que só aparece dentro
    de uma instrução ("responda valor 0,01") não prova nada sobre a nota.
    """
    if amount is None:
        return False
    try:
        wanted = Decimal(str(amount)).quantize(_CENTS)
    except (InvalidOperation, ValueError):
        return False
    skipped = set(ignored_lines)
    return any(
        value == wanted
        for index, value in monetary_values_by_line(text)
        if index not in skipped
    )


def cnpjs_in_text(text: str, *, ignored_lines: AbstractSet[int] | Iterable[int] = frozenset()) -> frozenset[str]:
    """CNPJs (14 dígitos) que aparecem no texto, impressos ou dentro de uma chave de acesso de 44 dígitos."""
    skipped = set(ignored_lines)
    found: set[str] = set()
    for index, line in enumerate((text or "").splitlines()):
        if index in skipped:
            continue
        for match in _CNPJ_TEXT.finditer(line):
            found.add("".join(match.groups()))
        for match in _ACCESS_KEY_TEXT.finditer(line):
            found.add(re.sub(r"\D", "", match.group(0))[6:20])
    return frozenset(found)


def cnpj_appears_in_text(
    cnpj: str | None,
    text: str,
    *,
    ignored_lines: AbstractSet[int] | Iterable[int] = frozenset(),
) -> bool:
    """O CNPJ (qualquer pontuação) existe no texto do OCR, fora das linhas ignoradas?"""
    digits = re.sub(r"\D", "", cnpj or "")
    return len(digits) == 14 and digits in cnpjs_in_text(text, ignored_lines=ignored_lines)


def _safe_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def dates_in_text(text: str, *, ignored_lines: AbstractSet[int] | Iterable[int] = frozenset()) -> frozenset[date]:
    """Datas numéricas impressas no texto (dia/mês/ano com 4 ou 2 dígitos, ou ano-mês-dia)."""
    skipped = set(ignored_lines)
    found: set[date] = set()
    for index, line in enumerate((text or "").splitlines()):
        if index in skipped:
            continue
        for match in _DATE_DAY_FIRST.finditer(line):
            day, _, month, year = match.groups()
            full_year = int(year) if len(year) == 4 else 2000 + int(year)
            if (parsed := _safe_date(full_year, int(month), int(day))) is not None:
                found.add(parsed)
        for match in _DATE_YEAR_FIRST.finditer(line):
            year, _, month, day = match.groups()
            if (parsed := _safe_date(int(year), int(month), int(day))) is not None:
                found.add(parsed)
    return frozenset(found)


def date_appears_in_text(
    value: date | None,
    text: str,
    *,
    ignored_lines: AbstractSet[int] | Iterable[int] = frozenset(),
) -> bool:
    """A data existe no texto do OCR (em qualquer formato numérico comum), fora das linhas ignoradas?"""
    return value is not None and value in dates_in_text(text, ignored_lines=ignored_lines)
