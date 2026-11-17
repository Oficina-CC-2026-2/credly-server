from __future__ import annotations

import json
import random
from datetime import date, timedelta
from pathlib import Path

# Se o seed.py usar outros IDs ou nomes de categoria, ajuste apenas esta lista:
TENANT_CATEGORIES = [
    {"id": "cat-food-01", "name": "Alimentação"},
    {"id": "cat-transport-01", "name": "Transporte"},
    {"id": "cat-lodging-01", "name": "Hospedagem"},
    {"id": "cat-health-01", "name": "Saúde"},
    {"id": "cat-office-01", "name": "Material de Escritório"},
]

MERCHANTS = [
    # Alimentação (8)
    ("RESTAURANTE SABOR DO CERRADO LTDA", "cat-food-01", "Alimentação", ["ALMOCO EXECUTIVO", "SUCO NATURAL 500ML"]),
    ("PADARIA E CONFEITARIA PAO QUENTE LTDA", "cat-food-01", "Alimentação", ["CAFE EXPRESSO", "PAO DE QUEIJO"]),
    ("BISTRO BRASILIA GASTRONOMIA LTDA", "cat-food-01", "Alimentação", ["REFEICAO CORPORATIVA", "AGUA MINERAL"]),
    ("CHURRASCARIA FOGO DO SUL LTDA", "cat-food-01", "Alimentação", ["ALMOCO RODIZIO EXECUTIVO", "REFRIGERANTE LATA"]),
    ("CANTINA MASSA ARTESANAL EIRELI", "cat-food-01", "Alimentação", ["ALMOCO PRATO EXECUTIVO", "SUCO LARANJA"]),
    ("CAFETERIA GRAO NOBRE TORREFACAO LTDA", "cat-food-01", "Alimentação", ["CAFE COADO ESPECIAL", "SANDUICHE NATURAL"]),
    ("LANCHONETE ESQUINA DO SABOR ME", "cat-food-01", "Alimentação", ["ALMOCO COMERCIAL", "AGUA COM GAS"]),
    ("DOCERIA E CAFE CENTRAL LTDA", "cat-food-01", "Alimentação", ["CAFE CAPPUCCINO", "TORTA SALGADA"]),
    # Transporte (8)
    ("AUTO POSTO AVENIDA COMBUSTIVEIS SA", "cat-transport-01", "Transporte", ["GASOLINA COMUM 32,40L"]),
    ("UBER DO BRASIL TECNOLOGIA LTDA", "cat-transport-01", "Transporte", ["VIAGEM CORPORATIVA AEROPORTO"]),
    ("ESTACIONAMENTO CENTRAL PARK LTDA", "cat-transport-01", "Transporte", ["ESTACIONAMENTO DIARIA"]),
    ("POSTO PLANALTO DERIVADOS DE PETROLEO LTDA", "cat-transport-01", "Transporte", ["GASOLINA ADITIVADA 28,10L"]),
    ("99 TECNOLOGIA TRANSPORTE URBANO LTDA", "cat-transport-01", "Transporte", ["DESLOCAMENTO CORPORATIVO UBER/99"]),
    ("AUTO POSTO EIXO NORTE LTDA", "cat-transport-01", "Transporte", ["ABASTECIMENTO GASOLINA COMUM"]),
    ("GARAGEM ROTATIVA ASA SUL LTDA", "cat-transport-01", "Transporte", ["ESTACIONAMENTO ROTATIVO 4H"]),
    ("REDE POSTOS CAPITAL COMBUSTIVEIS SA", "cat-transport-01", "Transporte", ["GASOLINA ADITIVADA 40,00L"]),
    # Hospedagem (5)
    ("HOTEL NACIONAL BRASILIA LTDA", "cat-lodging-01", "Hospedagem", ["DIARIA HOSPEDAGEM STANDARD"]),
    ("POUSADA PLANALTO HOTELARIA LTDA", "cat-lodging-01", "Hospedagem", ["HOSPEDAGEM EXECUTIVA 1 NOITE"]),
    ("GRAND HOTEL ALVORADA SA", "cat-lodging-01", "Hospedagem", ["DIARIA HOSPEDAGEM CORPORATIVA"]),
    ("FLAT EXECUTIVE SUITES LTDA", "cat-lodging-01", "Hospedagem", ["HOSPEDAGEM APARTAMENTO EXECUTIVO"]),
    ("HOTEL METROPOLITANO CENTRO LTDA", "cat-lodging-01", "Hospedagem", ["DIARIA HOSPEDAGEM SINGLE"]),
    # Saúde (4)
    ("DROGARIA SAUDE TOTAL SA", "cat-health-01", "Saúde", ["ANALGESICO", "CURATIVO ADESIVO"]),
    ("FARMACIA POPULAR BEM ESTAR LTDA", "cat-health-01", "Saúde", ["KIT PRIMEIROS SOCORROS SAUDE"]),
    ("DROGARIA CENTRAL FARMA LTDA", "cat-health-01", "Saúde", ["ANALGESICO COMPRIMIDOS", "ALCOOL GEL"]),
    ("REDE DROGARIAS BRASIL SA", "cat-health-01", "Saúde", ["TERMOMETRO DIGITAL SAUDE"]),
    # Material de Escritório (5)
    ("PAPELARIA E INFORMATICA CENTRAL LTDA", "cat-office-01", "Material de Escritório", ["RESMA PAPEL A4", "CANETA AZUL"]),
    ("KALUNGA COMERCIO E INDUSTRIA GRAFICA SA", "cat-office-01", "Material de Escritório", ["BLOCO NOTAS ADESIVAS", "MARCADOR TEXTO"]),
    ("SUPRIMENTOS CORPORATIVOS ESCRITORIO LTDA", "cat-office-01", "Material de Escritório", ["CARTUCHO TINTA IMPRESSORA"]),
    ("LIVRARIA E PAPELARIA UNIVERSITARIA LTDA", "cat-office-01", "Material de Escritório", ["CADERNO BROCHURA", "PASTA CATALOGO"]),
    ("DISTRIBUIDORA MATERIAL ESCRITORIO DF LTDA", "cat-office-01", "Material de Escritório", ["GRAMPEADOR METALICO", "CLIPS ACO"]),
]


def _make_valid_cnpj(rng: random.Random) -> str:
    base = [rng.randint(0, 9) for _ in range(8)] + [0, 0, 0, 1]
    w1 = [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]
    r1 = sum(d * w for d, w in zip(base, w1)) % 11
    base.append(0 if r1 < 2 else 11 - r1)

    w2 = [6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]
    r2 = sum(d * w for d, w in zip(base, w2)) % 11
    base.append(0 if r2 < 2 else 11 - r2)
    return "".join(map(str, base))


def _make_valid_cpf(rng: random.Random) -> str:
    while True:
        base = [rng.randint(0, 9) for _ in range(9)]
        if len(set(base)) > 1:
            break
    r1 = (sum(d * w for d, w in zip(base, range(10, 1, -1))) * 10) % 11
    base.append(0 if r1 >= 10 else r1)
    r2 = (sum(d * w for d, w in zip(base, range(11, 1, -1))) * 10) % 11
    base.append(0 if r2 >= 10 else r2)
    digits = "".join(map(str, base))
    return f"{digits[:3]}.{digits[3:6]}.{digits[6:9]}-{digits[9:]}"


def _format_cnpj(digits: str) -> str:
    return f"{digits[:2]}.{digits[2:5]}.{digits[5:8]}/{digits[8:12]}-{digits[12:]}"


def _inject_ocr_noise(text: str, level: str) -> str:
    if level == "clean":
        return text
    noisy = text.replace("CNPJ:", "CNP J").replace("TOTAL", "T0TAL")
    if level == "heavy":
        noisy = noisy.replace("R$ ", "RS").replace("0001-", "OOO1-").replace("EMISSAO:", "EMISSA0")
    return noisy


def generate_dataset(total: int = 30, seed: int = 42) -> Path:
    rng = random.Random(seed)
    out_path = Path("scripts/data/ocr_benchmark_30.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    start_date = date(2026, 10, 1)
    noise_profiles = ["clean", "medium", "heavy"]
    receipts: list[dict] = []

    for idx in range(1, total + 1):
        merchant_name, cat_id, cat_name, items = MERCHANTS[(idx - 1) % len(MERCHANTS)]
        cnpj = _make_valid_cnpj(rng)
        exp_date = start_date + timedelta(days=rng.randint(0, 42))
        amount = round(rng.uniform(22.50, 460.00), 2)
        noise_level = noise_profiles[(idx - 1) % len(noise_profiles)]

        date_str = exp_date.strftime("%d/%m/%Y") if idx % 2 == 0 else exp_date.isoformat()
        amount_str = f"{amount:.2f}".replace(".", ",") if idx % 3 != 0 else f"{amount:.2f}"

        # Inclui CPF sintetico valido em ~33% dos cupons para auditar a S6-04
        has_cpf = idx % 3 == 0
        cpf_formatted = _make_valid_cpf(rng) if has_cpf else None
        cpf_line = f"CONSUMIDOR CPF: {cpf_formatted}\n" if cpf_formatted else ""

        # Em 5 casos, simula divergencia com o valor digitado (aciona revisao S5-04)
        has_divergence = idx % 6 == 0
        typed_amount = round(amount + 25.00, 2) if has_divergence else amount

        raw_receipt = (
            f"{merchant_name}\n"
            f"CNPJ: {_format_cnpj(cnpj)}\n"
            f"DOCUMENTO AUXILIAR DA NOTA FISCAL DE CONSUMIDOR ELETRONICA\n"
            f"{cpf_line}"
            f"ITEM 001 {items[0]} .... R$ {amount_str}\n"
            f"VALOR TOTAL R$ {amount_str}\n"
            f"EMISSAO: {date_str} 12:34:10\n"
            f"CHAVE DE ACESSO: 532611{cnpj}650010000123451000123456\n"
        )

        receipts.append(
            {
                "id": f"nota_{idx:02d}",
                "noise_profile": noise_level,
                "scenario": (
                    "divergencia_valor"
                    if has_divergence
                    else ("com_cpf_lgpd" if has_cpf else "fluxo_padrao")
                ),
                "ocr_text": _inject_ocr_noise(raw_receipt, noise_level),
                "typed_amount": typed_amount,
                "synthetic_cpf": cpf_formatted,
                "expected": {
                    "amount": amount,
                    "expense_date": exp_date.isoformat(),
                    "issuer_cnpj": cnpj,
                    "category_id": cat_id,
                    "category_name": cat_name,
                },
            }
        )

    payload = {
        "metadata": {
            "description": "Base sintetica de 30 cupons fiscais para benchmark S5-13 e artigo S6-12",
            "seed": seed,
            "total_receipts": len(receipts),
            "categories_catalog": TENANT_CATEGORIES,
        },
        "receipts": receipts,
    }

    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Base sintetica gerada com {len(receipts)} cupons em: {out_path}")
    return out_path


if __name__ == "__main__":
    generate_dataset(total=30, seed=42)