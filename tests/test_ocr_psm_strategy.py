"""Tesseract: --psm configurável (padrão 6) e fallback quando a leitura não acha o total."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import io
import shutil
import uuid

from PIL import Image
import pytest
from pydantic import ValidationError

from app.db.seed_demo import NotaDemo, renderizar_nota
from app.infrastructure.settings import Settings
from app.modules.ocr import worker
from app.modules.ocr.worker import extract_text

TOTAL_TEXT = "RESTAURANTE CENTRAL\nCNPJ 45.997.418/0001-53\nTOTAL R$ 280,84"
NO_TOTAL_TEXT = "RESTAURANTE CENTRAL\nCNPJ 45.997.418/0001-53\nCUPOM FISCAL"
ITEMS_ONLY_TEXT = "RESTAURANTE CENTRAL\nCAFE R$ 12,00\nPAO R$ 8,00"


def _png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (200, 80), "white").save(buffer, format="PNG")
    return buffer.getvalue()


class FakeTesseract:
    """Responde por modo (--psm); registra a ordem das chamadas."""

    def __init__(self, by_psm: dict[int | None, str]):
        self.by_psm = by_psm
        self.calls: list[int | None] = []

    def __call__(self, image, lang=None, config=""):
        psm = int(config.split("--psm ")[1].split()[0]) if "--psm" in config else None
        self.calls.append(psm)
        return self.by_psm.get(psm, "")


@pytest.fixture
def default_settings(monkeypatch):
    monkeypatch.setattr(worker, "get_settings", lambda: Settings())


def _install(monkeypatch, fake: FakeTesseract) -> FakeTesseract:
    monkeypatch.setattr(worker.pytesseract, "image_to_string", fake)
    return fake


def test_default_mode_is_psm_6_not_the_tesseract_default(monkeypatch, default_settings):
    """Relatório: `extract_text` rodava sem --psm (modo 3) e o TOTAL sumia em 20 de 20 notas."""
    fake = _install(monkeypatch, FakeTesseract({None: NO_TOTAL_TEXT, 3: NO_TOTAL_TEXT, 6: TOTAL_TEXT}))

    text = extract_text(_png())

    assert text == TOTAL_TEXT
    assert fake.calls == [6]


def test_reading_that_found_the_total_is_not_retried_in_other_modes(monkeypatch, default_settings):
    fake = _install(monkeypatch, FakeTesseract({6: TOTAL_TEXT, 11: "outra leitura", 3: "outra"}))

    extract_text(_png())

    assert fake.calls == [6]


def test_falls_back_to_psm_11_and_then_3_until_a_total_shows_up(monkeypatch, default_settings):
    fake = _install(monkeypatch, FakeTesseract({6: NO_TOTAL_TEXT, 11: ITEMS_ONLY_TEXT, 3: TOTAL_TEXT}))

    text = extract_text(_png())

    assert text == TOTAL_TEXT
    assert fake.calls == [6, 11, 3]


def test_stops_at_the_first_fallback_that_finds_the_total(monkeypatch, default_settings):
    fake = _install(monkeypatch, FakeTesseract({6: NO_TOTAL_TEXT, 11: TOTAL_TEXT, 3: "não deve rodar"}))

    assert extract_text(_png()) == TOTAL_TEXT
    assert fake.calls == [6, 11]


def test_without_any_total_keeps_the_best_reading_not_the_last(monkeypatch, default_settings):
    fake = _install(monkeypatch, FakeTesseract({6: NO_TOTAL_TEXT, 11: ITEMS_ONLY_TEXT, 3: "ruído"}))

    text = extract_text(_png())

    assert text == ITEMS_ONLY_TEXT  # tem valores monetários; as outras não têm nenhum
    assert fake.calls == [6, 11, 3]


def test_a_failing_fallback_mode_does_not_lose_the_first_reading(monkeypatch, default_settings):
    def fake(image, lang=None, config=""):
        if "--psm 6" in config:
            return NO_TOTAL_TEXT
        raise worker.pytesseract.TesseractError(1, "boom")

    monkeypatch.setattr(worker.pytesseract, "image_to_string", fake)

    assert extract_text(_png()) == NO_TOTAL_TEXT


def test_explicit_psm_runs_only_that_mode(monkeypatch, default_settings):
    fake = _install(monkeypatch, FakeTesseract({4: NO_TOTAL_TEXT, 6: TOTAL_TEXT}))

    assert extract_text(_png(), psm=4) == NO_TOTAL_TEXT
    assert fake.calls == [4]


def test_explicit_psm_with_explicit_fallbacks(monkeypatch, default_settings):
    fake = _install(monkeypatch, FakeTesseract({4: NO_TOTAL_TEXT, 7: TOTAL_TEXT}))

    assert extract_text(_png(), psm=4, fallback_psms=[7, 4]) == TOTAL_TEXT
    assert fake.calls == [4, 7]


def test_modes_come_from_the_settings(monkeypatch):
    configured = Settings(ocr_tesseract_psm=11, ocr_tesseract_fallback_psms="4")
    monkeypatch.setattr(worker, "get_settings", lambda: configured)
    fake = _install(monkeypatch, FakeTesseract({11: NO_TOTAL_TEXT, 4: TOTAL_TEXT, 6: "não"}))

    assert extract_text(_png()) == TOTAL_TEXT
    assert fake.calls == [11, 4]


def test_the_language_is_still_tried_first_and_dropped_when_tesseract_lacks_it(monkeypatch, default_settings):
    seen: list[tuple[str | None, str]] = []

    def fake(image, lang=None, config=""):
        seen.append((lang, config))
        if lang is not None:
            raise worker.pytesseract.TesseractError(1, "Error opening data file por.traineddata")
        return TOTAL_TEXT

    monkeypatch.setattr(worker.pytesseract, "image_to_string", fake)

    assert extract_text(_png()) == TOTAL_TEXT
    assert seen == [("por+eng", "--psm 6"), (None, "--psm 6")]


def test_settings_defaults_and_validation():
    defaults = Settings()
    assert defaults.ocr_tesseract_psm == 6
    assert defaults.ocr_tesseract_fallback_psm_list == [11, 3]
    assert Settings(ocr_tesseract_fallback_psms="").ocr_tesseract_fallback_psm_list == []
    with pytest.raises(ValidationError):
        Settings(ocr_tesseract_psm=14)
    with pytest.raises(ValidationError):
        Settings(ocr_tesseract_fallback_psms="6,abc")
    with pytest.raises(ValidationError):
        Settings(ocr_tesseract_fallback_psms="99")


# --- com o Tesseract de verdade (só roda onde o binário existe; a imagem do Docker tem) ---------


def _seed_receipt(valor: str, i: int) -> bytes:
    return renderizar_nota(
        NotaDemo(
            tenant_id=uuid.uuid4(),
            object_key="x",
            estabelecimento="Restaurante Sabor da Terra",
            cnpj="45.997.418/0001-53",
            cliente="Empresa Alfa",
            categoria="Alimentação",
            valor=Decimal(valor),
            data=date(2026, 10, 1 + i),
        )
    )


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="Tesseract não instalado")
@pytest.mark.parametrize("valor", ["87.50", "1234.56", "19.90", "403.07", "2599.00"])
def test_real_tesseract_reads_the_total_of_the_seed_receipts(valor):
    from app.db.seed_demo import _numero_br

    text = extract_text(_seed_receipt(valor, 3))

    assert _numero_br(Decimal(valor)) in text
    assert "TOTAL" in text.upper()
