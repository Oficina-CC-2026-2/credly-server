"""Sinais antifraude de uma despesa com nota: divergência entre o lido e o declarado, duplicidade.

Os alertas ficam em ``Receipt.risk_alerts`` como lista de ``{"code", "message", "details"}``.
Só o aprovador os vê; o colaborador não recebe o bloco antifraude na API.

- Divergências (valor, categoria, data, CNPJ do emitente) comparam o que a leitura da nota encontrou
  (``Receipt.ocr_extracted_*``) com o que está declarado na despesa. São recalculadas sempre
  que o declarado muda (correção, edição). O CNPJ digitado prevalece na exportação contábil;
  se a nota diz outro, o aprovador vê o alerta ``divergencia_cnpj``. O CNPJ digitado nunca
  alimenta as regras de duplicidade: elas só usam o que a leitura da nota encontrou.
- Duplicidade (chave de acesso da NFC-e; CNPJ + data + valor) é marcada nas duas despesas.
  O mesmo arquivo (SHA-256) nem chega a virar segunda despesa: o registro é recusado.
"""

import re
from datetime import date
from decimal import Decimal
from typing import Any, Mapping
from uuid import UUID

from sqlalchemy import and_, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import object_storage
from app.db.postgres.models import Expense, ExpenseCategory, Receipt, ReceiptOcrStatus
from app.domain.clock import today_sao_paulo  # noqa: F401  (reexportado: trips.py usa antifraud.today_sao_paulo)
from app.domain.cnpj import format_cnpj, is_valid_cnpj, normalize_cnpj
from app.modules.policies.engine import receipt_required_in
from app.domain.nfce.access_key import InvalidAccessKeyError, NfceAccessKey

ALERT_VALUE = "divergencia_valor"
ALERT_CATEGORY = "divergencia_categoria"
ALERT_DATE = "divergencia_data"
ALERT_CNPJ = "divergencia_cnpj"
ALERT_DUPLICATE_KEY = "duplicidade_chave_nfce"
ALERT_DUPLICATE_FISCAL = "duplicidade_cnpj_data_valor"
ALERT_DUPLICATE_FILE = "duplicidade_arquivo"
ALERT_READ_FAILED = "leitura_da_nota_falhou"
# Despesa sem comprovante. Não há nota, então não há onde gravar: o alerta é calculado (como o de
# leitura que falhou). Dois casos: a política exige a nota (bloqueante) ou não exige (informativo).
ALERT_RECEIPT_REQUIRED_MISSING = "comprovante_obrigatorio_ausente"
ALERT_NO_RECEIPT = "sem_comprovante"
ALERT_FILE_CHANGED = "arquivo_alterado_apos_registro"

DIVERGENCE_CODES = frozenset({ALERT_VALUE, ALERT_CATEGORY, ALERT_DATE, ALERT_CNPJ})
DUPLICATE_CODES = frozenset({ALERT_DUPLICATE_KEY, ALERT_DUPLICATE_FISCAL, ALERT_DUPLICATE_FILE})
DUPLICATE_FILE_MESSAGE = (
    "O mesmo arquivo de comprovante já está anexado a outra despesa da empresa"
)

# Sinais que só informam o aprovador: aparecem no bloco antifraude, mas não exigem decisão por
# despesa e não tiram a viagem do lote automático. Todo outro alerta é bloqueante.
INFORMATIONAL_CODES = frozenset({ALERT_NO_RECEIPT})
SEVERITY_BLOCKING = "bloqueante"
SEVERITY_INFORMATIONAL = "informativo"

# Leitura que terminou sem resultado: ninguém conferiu o valor contra a nota, então a despesa
# não pode seguir no lote automático. O alerta é calculado do estado do comprovante, não gravado.
UNREAD_OCR_STATUSES = frozenset({ReceiptOcrStatus.falhou, ReceiptOcrStatus.erro})

SOURCE_OCR = "ocr"
SOURCE_SEFAZ = "sefaz"

# Mesma tolerância que a validação do OCR usa para o valor digitado.
AMOUNT_TOLERANCE = Decimal("0.05")

# O alerta de divergência de valor do OCR (comparado com o digitado) é coberto por ALERT_VALUE.
_SUPERSEDED_OCR_ALERTS = frozenset({"divergencia_valor_digitado"})
_OCR_ALERT_MESSAGES = {
    "texto_ocr_vazio": "O OCR não conseguiu ler texto na nota",
    "valor_ausente_ou_zerado": "O valor não foi encontrado na nota",
    "valor_invalido": "O valor lido na nota é inválido",
    "data_formato_invalido": "A data lida na nota tem formato inválido",
    "data_ausente": "A data não foi encontrada na nota",
    "data_no_futuro": "A data lida na nota está no futuro",
    "cnpj_invalido_digito_verificador": "O CNPJ lido na nota é inválido (dígito verificador)",
    "cnpj_ausente": "O CNPJ do emissor não foi encontrado na nota",
    "categoria_fora_do_catalogo": "A categoria sugerida pela leitura não existe no catálogo da empresa",
    "valor_nao_encontrado_no_texto": "O valor informado pela leitura não aparece no texto da nota",
    "cnpj_nao_encontrado_no_texto": "O CNPJ informado pela leitura não aparece no texto da nota",
    "data_nao_encontrada_no_texto": "A data informada pela leitura não aparece no texto da nota",
    "possivel_injecao_prompt": "O texto da nota contém instruções dirigidas ao leitor automático",
}

_ACCESS_KEY_TEXT = re.compile(r"(?<!\d)(?:\d{4}(?:[ \t]\d{4}){10}|\d{44})(?!\d)")


def brl(value: Decimal) -> str:
    text_value = f"{value:,.2f}"
    return "R$ " + text_value.replace(",", "X").replace(".", ",").replace("X", ".")


def make_alert(code: str, message: str, **details: Any) -> dict[str, Any]:
    return {"code": code, "message": message, "details": details}


def read_failed_alert() -> dict[str, Any]:
    return make_alert(
        ALERT_READ_FAILED,
        "A leitura automática da nota falhou; o valor declarado não foi conferido com o comprovante",
    )


def missing_receipt_alert(expense: Expense) -> dict[str, Any] | None:
    """Sinal da despesa sem comprovante, ou ``None`` quando ela tem nota.

    "Obrigatório e ausente" é a violação que a avaliação de política já registrou no motivo; sem ela,
    a política não exige nota para esse valor e o alerta só informa. Não olha ``Expense.receipt``
    (pode não estar carregado): ``has_receipt`` é a coluna que diz se há nota.
    """
    if expense.has_receipt:
        return None
    if receipt_required_in(expense.policy_reasons):
        return make_alert(
            ALERT_RECEIPT_REQUIRED_MISSING,
            "A política exige comprovante para esta despesa e nenhum foi anexado",
            amount=str(expense.amount),
        )
    return make_alert(
        ALERT_NO_RECEIPT,
        "Despesa sem comprovante (a política não exige comprovante para este valor)",
        amount=str(expense.amount),
    )


def is_blocking(alert: Mapping[str, Any]) -> bool:
    return alert.get("code") not in INFORMATIONAL_CODES


def severity_of(alert: Mapping[str, Any]) -> str:
    return SEVERITY_BLOCKING if is_blocking(alert) else SEVERITY_INFORMATIONAL


def file_changed_alert(registered_sha256: str, read_sha256: str) -> dict[str, Any]:
    return make_alert(
        ALERT_FILE_CHANGED,
        "O arquivo lido pelo OCR é diferente do que foi enviado com a despesa",
        registered_sha256=registered_sha256,
        read_sha256=read_sha256,
    )


def ocr_source_alerts(codes: list[str]) -> list[dict[str, Any]]:
    """Alertas que o próprio OCR levantou (CNPJ inválido, data ausente, categoria fora do catálogo)."""
    alerts = []
    for code in dict.fromkeys(codes):
        if code in _SUPERSEDED_OCR_ALERTS:
            continue
        message = _OCR_ALERT_MESSAGES.get(code, code.replace("_", " ").capitalize())
        alerts.append(make_alert(code, message))
    return alerts


def find_access_key(ocr_text: str) -> str | None:
    """Chave de acesso de NFC-e impressa no texto do OCR (44 dígitos, com ou sem espaços)."""
    for match in _ACCESS_KEY_TEXT.finditer(ocr_text or ""):
        try:
            return NfceAccessKey.parse(match.group(0)).digits
        except InvalidAccessKeyError:
            continue
    return None


def divergence_alerts(
    *,
    declared_amount: Decimal,
    declared_category_id: UUID,
    declared_date: date,
    read_amount: Decimal | None,
    read_category_id: UUID | None,
    read_date: date | None,
    source: str | None,
    category_names: Mapping[UUID, str] | None = None,
    declared_cnpj: str | None = None,
    read_cnpj: str | None = None,
) -> list[dict[str, Any]]:
    """Diferenças entre o que a nota diz e o que está declarado na despesa.

    O CNPJ só entra quando os dois lados existem e o lido tem dígito verificador válido: sem
    CNPJ digitado não há o que comparar, e uma leitura quebrada não prova divergência.
    """
    names = category_names or {}
    by_sefaz = source == SOURCE_SEFAZ
    alerts: list[dict[str, Any]] = []
    if read_amount is not None and abs(read_amount - declared_amount) > AMOUNT_TOLERANCE:
        origin = "total da NFC-e na SEFAZ" if by_sefaz else "valor lido na nota"
        alerts.append(make_alert(
            ALERT_VALUE,
            f"Valor declarado ({brl(declared_amount)}) difere do {origin} ({brl(read_amount)})",
            declared=str(declared_amount), read=str(read_amount), source=source,
        ))
    if read_category_id is not None and read_category_id != declared_category_id:
        declared_name = names.get(declared_category_id, str(declared_category_id))
        read_name = names.get(read_category_id, str(read_category_id))
        alerts.append(make_alert(
            ALERT_CATEGORY,
            f"Categoria declarada ({declared_name}) difere da categoria sugerida pela leitura "
            f"da nota ({read_name})",
            declared=str(declared_category_id), declared_name=names.get(declared_category_id),
            read=str(read_category_id), read_name=names.get(read_category_id), source=source,
        ))
    if read_date is not None and read_date != declared_date:
        origin = "emissão da NFC-e" if by_sefaz else "data lida na nota"
        alerts.append(make_alert(
            ALERT_DATE,
            f"Data declarada ({declared_date:%d/%m/%Y}) difere da {origin} ({read_date:%d/%m/%Y})",
            declared=declared_date.isoformat(), read=read_date.isoformat(), source=source,
        ))
    declared_digits = normalize_cnpj(declared_cnpj or "")
    read_digits = normalize_cnpj(read_cnpj or "")
    if declared_digits and is_valid_cnpj(read_digits) and declared_digits != read_digits:
        origin = "CNPJ do emitente na SEFAZ" if by_sefaz else "CNPJ lido na nota"
        alerts.append(make_alert(
            ALERT_CNPJ,
            f"CNPJ do emitente informado ({format_cnpj(declared_digits)}) difere do {origin} "
            f"({format_cnpj(read_digits)})",
            declared=declared_digits, read=read_digits, source=source,
        ))
    return alerts


def replace_alerts(
    current: list[dict[str, Any]] | None, codes: frozenset[str], new: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Troca os alertas dos ``codes`` pelos novos, mantendo os demais. Devolve uma lista nova."""
    kept = [alert for alert in (current or []) if alert.get("code") not in codes]
    return kept + new


async def category_names(
    db: AsyncSession, tenant_id: UUID, category_ids: set[UUID | None]
) -> dict[UUID, str]:
    wanted = {category_id for category_id in category_ids if category_id is not None}
    if not wanted:
        return {}
    rows = await db.execute(
        select(ExpenseCategory.id, ExpenseCategory.name).where(
            ExpenseCategory.tenant_id == tenant_id, ExpenseCategory.id.in_(wanted)
        )
    )
    return {category_id: name for category_id, name in rows.all()}


def has_ocr_evidence(receipt: Receipt | None) -> bool:
    """A leitura da nota terminou e deixou valores para comparar com o declarado."""
    return receipt is not None and any((
        receipt.ocr_extracted_amount is not None,
        receipt.ocr_extracted_category_id is not None,
        receipt.ocr_extracted_date is not None,
        receipt.issuer_cnpj is not None,
    ))


async def refresh_divergence_alerts(db: AsyncSession, expense: Expense, receipt: Receipt) -> None:
    """Recalcula as divergências com os valores declarados de agora (após correção ou edição)."""
    names = await category_names(
        db, expense.tenant_id, {expense.category_id, receipt.ocr_extracted_category_id}
    )
    receipt.risk_alerts = replace_alerts(
        receipt.risk_alerts,
        DIVERGENCE_CODES,
        divergence_alerts(
            declared_amount=expense.amount,
            declared_category_id=expense.category_id,
            declared_date=expense.expense_date,
            read_amount=receipt.ocr_extracted_amount,
            read_category_id=receipt.ocr_extracted_category_id,
            read_date=receipt.ocr_extracted_date,
            source=receipt.ocr_source,
            category_names=names,
            declared_cnpj=expense.issuer_cnpj,
            read_cnpj=receipt.issuer_cnpj,
        ),
    )


def reset_receipt_evidence(receipt: Receipt) -> None:
    """A nota trocou: leitura, alertas e impressão digital da anterior deixam de valer."""
    receipt.content_sha256 = None
    receipt.nfce_access_key = None
    receipt.issuer_cnpj = None
    receipt.ocr_extracted_amount = None
    receipt.ocr_extracted_category_id = None
    receipt.ocr_extracted_date = None
    receipt.ocr_confidence = None
    receipt.ocr_source = None
    receipt.risk_alerts = []


def _match_entry(expense: Expense) -> dict[str, str]:
    return {
        "expense_id": str(expense.id),
        "trip_id": str(expense.trip_id),
        "amount": str(expense.amount),  # valor e data no momento em que a duplicidade foi detectada
        "expense_date": expense.expense_date.isoformat(),
    }


def _add_match(
    receipt: Receipt, code: str, message: str, entry: dict[str, str]
) -> None:
    alerts = list(receipt.risk_alerts or [])
    for index, alert in enumerate(alerts):
        if alert.get("code") != code:
            continue
        matches = list(alert.get("details", {}).get("matches", []))
        if all(match["expense_id"] != entry["expense_id"] for match in matches):
            matches.append(entry)
        alerts[index] = make_alert(code, alert["message"], matches=matches)
        receipt.risk_alerts = alerts
        return
    alerts.append(make_alert(code, message, matches=[entry]))
    receipt.risk_alerts = alerts


async def _serialize_tenant_checks(db: AsyncSession, tenant_id: UUID) -> None:
    """Duas leituras de OCR da mesma nota, ao mesmo tempo, não se enxergam; o bloqueio resolve."""
    if db.get_bind().dialect.name == "postgresql":
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"antifraude-duplicidade:{tenant_id}"},
        )


async def flag_duplicates(db: AsyncSession, expense: Expense, receipt: Receipt) -> int:
    """Marca nesta despesa e na(s) outra(s) a duplicidade por chave NFC-e ou CNPJ + data + valor.

    Vale para toda a empresa (tenant), de qualquer viagem e de qualquer colaborador, e inclui
    despesas já decididas. Devolve quantas outras despesas combinam.
    """
    if not receipt.nfce_access_key and not (
        receipt.issuer_cnpj and receipt.ocr_extracted_date and receipt.ocr_extracted_amount
    ):
        return 0
    await _serialize_tenant_checks(db, expense.tenant_id)
    others = (
        select(Receipt, Expense)
        .join(Expense, and_(Expense.id == Receipt.expense_id, Expense.tenant_id == Receipt.tenant_id))
        .where(Receipt.tenant_id == expense.tenant_id, Receipt.id != receipt.id)
    )
    by_key: list[tuple[Receipt, Expense]] = []
    if receipt.nfce_access_key:
        by_key = [
            (other, other_expense)
            for other, other_expense in (
                await db.execute(others.where(Receipt.nfce_access_key == receipt.nfce_access_key))
            ).all()
        ]
    by_fiscal: list[tuple[Receipt, Expense]] = []
    if receipt.issuer_cnpj and receipt.ocr_extracted_date and receipt.ocr_extracted_amount:
        already = {other.id for other, _ in by_key}
        by_fiscal = [
            (other, other_expense)
            for other, other_expense in (
                await db.execute(others.where(
                    Receipt.issuer_cnpj == receipt.issuer_cnpj,
                    Receipt.ocr_extracted_date == receipt.ocr_extracted_date,
                    Receipt.ocr_extracted_amount == receipt.ocr_extracted_amount,
                ))
            ).all()
            if other.id not in already
        ]

    own_message = {
        ALERT_DUPLICATE_KEY: "A chave de acesso desta NFC-e já foi usada em outra despesa da empresa",
        ALERT_DUPLICATE_FISCAL: (
            "Outra despesa da empresa tem o mesmo CNPJ, data e valor lidos na nota"
        ),
    }
    for code, found in ((ALERT_DUPLICATE_KEY, by_key), (ALERT_DUPLICATE_FISCAL, by_fiscal)):
        for other, other_expense in found:
            _add_match(receipt, code, own_message[code], _match_entry(other_expense))
            _add_match(other, code, own_message[code], _match_entry(expense))
    return len(by_key) + len(by_fiscal)


def flag_duplicate_file(
    receipt: Receipt, expense: Expense, other: Receipt, other_expense: Expense
) -> None:
    """Mesmo arquivo em duas notas já existentes: marca as duas despesas.

    Só uma nota por empresa pode guardar o SHA-256 (restrição única), então a segunda fica sem
    hash e a duplicidade fica registrada aqui, como nos outros alertas de duplicidade. Quem
    chama é a rotina que preenche o hash das notas antigas; o registro novo recusa o arquivo
    repetido com 409 antes de chegar aqui.
    """
    _add_match(receipt, ALERT_DUPLICATE_FILE, DUPLICATE_FILE_MESSAGE, _match_entry(other_expense))
    _add_match(other, ALERT_DUPLICATE_FILE, DUPLICATE_FILE_MESSAGE, _match_entry(expense))


async def unflag_duplicates_of(db: AsyncSession, tenant_id: UUID, expense_id: UUID) -> None:
    """A despesa saiu (excluída ou trocou de nota): as outras deixam de apontar para ela."""
    flagged = (
        await db.scalars(
            select(Receipt).where(
                Receipt.tenant_id == tenant_id,
                Receipt.expense_id != expense_id,
                func.json_array_length(Receipt.risk_alerts) > 0,
            )
        )
    ).all()
    target = str(expense_id)
    for other in flagged:
        alerts = []
        changed = False
        for alert in other.risk_alerts or []:
            if alert.get("code") not in DUPLICATE_CODES:
                alerts.append(alert)
                continue
            matches = [
                match for match in alert.get("details", {}).get("matches", [])
                if match.get("expense_id") != target
            ]
            if len(matches) == len(alert.get("details", {}).get("matches", [])):
                alerts.append(alert)
                continue
            changed = True
            if matches:
                alerts.append(make_alert(alert["code"], alert["message"], matches=matches))
        if changed:
            other.risk_alerts = alerts


# --- impressão digital do arquivo ----------------------------------------------------------


class ReceiptFileError(Exception):
    """Base dos erros ao ler a nota no armazenamento para calcular o SHA-256."""


class ReceiptFileMissing(ReceiptFileError):
    """O objeto da nota não existe no armazenamento (nunca enviado ou já apagado)."""


class ReceiptFileRejected(ReceiptFileError):
    """Chave inválida ou conteúdo que não é JPEG, PNG ou PDF; a mensagem é segura para o cliente."""


class ReceiptStorageDown(ReceiptFileError):
    """O armazenamento não respondeu."""


def receipt_content_sha256(storage: Any, tenant_id: UUID, object_key: str) -> str:
    """SHA-256 (hex minúsculo) dos bytes da nota. BLOQUEANTE: chame com ``asyncio.to_thread``.

    Usa ``S3ReceiptStorage.fetch_verified_receipt`` (fatia de uploads): lê o objeto pelo endereço
    interno do armazenamento, confere o conteúdo (magic bytes x extensão da chave), apaga o que for
    inválido e devolve o ``sha256`` dos mesmos bytes que foram conferidos. O hash vem do servidor,
    nunca do cliente.
    """
    try:
        return storage.fetch_verified_receipt(tenant_id, object_key).sha256
    except object_storage.ReceiptNotInStorage:
        raise ReceiptFileMissing("Nota não encontrada no armazenamento") from None
    except object_storage.InvalidReceiptUpload as exc:
        raise ReceiptFileRejected(str(exc)) from None
    except (object_storage.ReceiptStorageError, OSError, TimeoutError):
        raise ReceiptStorageDown("Armazenamento de notas indisponível") from None
