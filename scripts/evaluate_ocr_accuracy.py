from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import os
import re
import statistics
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Any
from pathlib import Path
from types import SimpleNamespace
from typing import Any

# Ancora caminhos e leitura do .env na raiz do repositorio (credly-server-main)
ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
os.chdir(ROOT_DIR)

from app.application.use_cases.ocr_extraction import ExtractReceiptOcrUseCase
from app.infrastructure.services.llm_provider import OpenAICompatibleLLMProvider
from app.infrastructure.settings import Settings, get_settings


class _DeterministicDemoLLMProvider:
    """Provedor offline para validar o pipeline de benchmark sem LLM ativo."""

    model_name = "mock-deterministic-v1"

    async def complete_json(self, system_prompt: str, user_prompt: str) -> str:
        return self._respond(user_prompt)

    async def generate_json(self, system_prompt: str, user_prompt: str) -> str:
        return self._respond(user_prompt)

    # O caso de uso chama o provedor de forma síncrona (como o OpenAICompatibleLLMProvider).
    def extract_json(self, system_prompt: str, user_prompt: str) -> str:
        return self._respond(user_prompt)

    def _respond(self, text: str) -> str:
        val_match = re.search(r"V[A4]L[O0]R\s+T[O0]T[A4]L\s+R\$?\s*([\d.,]+)", text)
        amount_raw = val_match.group(1) if val_match else "0.00"
        amount = float(amount_raw.replace(".", "").replace(",", "."))

        date_match = re.search(r"EMISSA[O0]:?\s*(\d{2}/\d{2}/\d{4}|\d{4}-\d{2}-\d{2})", text)
        date_val = date_match.group(1) if date_match else "2026-10-01"

        cnpj_match = re.search(r"CNP\s*J:?\s*([\dO]{2}\.[\dO]{3}\.[\dO]{3}/[\dO]{4}-[\dO]{2})", text)
        cnpj_val = cnpj_match.group(1).replace("O", "0") if cnpj_match else ""

        upper = text.upper()
        if any(k in upper for k in ("RESTAURANTE", "PADARIA", "BISTRO", "CHURRASCARIA", "CANTINA", "CAFETERIA", "LANCHONETE", "DOCERIA")):
            cat = "Alimentação"
        elif any(k in upper for k in ("POSTO", "GASOLINA", "UBER", "99 TECNOLOGIA", "ESTACIONAMENTO", "GARAGEM")):
            cat = "Transporte"
        elif any(k in upper for k in ("HOTEL", "POUSADA", "FLAT", "HOSPEDAGEM")):
            cat = "Hospedagem"
        elif any(k in upper for k in ("DROGARIA", "FARMACIA", "DROGARIAS", "SAUDE")):
            cat = "Saúde"
        else:
            cat = "Material de Escritório"

        return json.dumps(
            {
                "valor": amount,
                "data": date_val,
                "cnpj_emissor": cnpj_val,
                "categoria_sugerida": cat,
                "confianca_campos": {
                    "valor": 0.98,
                    "data": 0.96,
                    "cnpj_emissor": 0.97,
                    "categoria_sugerida": 0.92,
                },
            },
            ensure_ascii=False,
        )


def _normalize_digits(value: str | None) -> str | None:
    if not value:
        return None
    digits = "".join(ch for ch in value if ch.isdigit())
    return digits or None


def _build_llm_provider(settings: Settings, use_mock: bool) -> Any:
    if use_mock:
        return _DeterministicDemoLLMProvider()

    sig = inspect.signature(OpenAICompatibleLLMProvider.__init__)
    params = sig.parameters
    if "settings" in params:
        return OpenAICompatibleLLMProvider(settings=settings)

    candidate_kwargs = {
        "base_url": settings.llm_base_url,
        "api_key": settings.llm_api_key,
        "model": settings.llm_model,
        "model_name": settings.llm_model,
        "timeout_seconds": settings.llm_timeout_seconds,
        "timeout": settings.llm_timeout_seconds,
        "use_response_format": settings.llm_use_response_format,
    }
    filtered = {k: v for k, v in candidate_kwargs.items() if k in params}
    return OpenAICompatibleLLMProvider(**filtered)


def _build_use_case(provider: Any, threshold: float) -> ExtractReceiptOcrUseCase:
    sig = inspect.signature(ExtractReceiptOcrUseCase.__init__)
    params = sig.parameters
    kwargs: dict[str, Any] = {}
    if "llm_provider" in params:
        kwargs["llm_provider"] = provider
    elif "provider" in params:
        kwargs["provider"] = provider

    if "confidence_threshold" in params:
        kwargs["confidence_threshold"] = threshold
    return ExtractReceiptOcrUseCase(**kwargs)


async def _invoke_execute(
    use_case: ExtractReceiptOcrUseCase,
    ocr_text: str,
    typed_amount: float | None,
    categories: list[dict[str, str]],
) -> Any:
    sig = inspect.signature(use_case.execute)
    params = sig.parameters
    kwargs: dict[str, Any] = {}

    for name in ("raw_ocr_text", "ocr_text", "raw_text", "text"):
        if name in params:
            kwargs[name] = ocr_text
            break

    if "typed_amount" in params:
        kwargs["typed_amount"] = typed_amount

    category_objects = [SimpleNamespace(id=c["id"], name=c["name"]) for c in categories]
    for cat_param in ("available_categories", "categories", "tenant_categories", "category_catalog"):
        if cat_param in params:
            kwargs[cat_param] = category_objects
            break

    result = use_case.execute(**kwargs)
    if inspect.isawaitable(result):
        return await result
    return result


def _print_markdown_summary(report: dict[str, Any]) -> None:
    acc = report["accuracy_pct"]
    lat = report["latency_ms"]
    print("\n=== TABELA DE ACURACIA POR CAMPO (S5-13 / S6-12) ===")
    print("| Campo / Metrica | Acertos | Total | Acuracia (%) |")
    print("|---|---:|---:|---:|")
    total = report["total_receipts"]
    counts = report["hits_count"]
    rows = [
        ("Valor (exato <= R$ 0,01)", "amount_exact"),
        ("Valor (tolerancia <= R$ 0,05)", "amount_tol_005"),
        ("Data de emissao", "expense_date"),
        ("CNPJ do emissor (14 digitos)", "issuer_cnpj"),
        ("Categoria sugerida (ID catalogo)", "category"),
        ("Recibo completo (todos os campos)", "all_fields_exact"),
    ]
    for label, key in rows:
        print(f"| {label} | {counts[key]} | {total} | {acc[key]:.2f}% |")

    print("\n=== ACURACIA COMPLETA POR PERFIL DE RUIDO OCR ===")
    print("| Perfil de ruido | Recibos | Acuracia completa (%) | Auto-validados (%) |")
    print("|---|---:|---:|---:|")
    for profile, stats in report["by_noise_profile"].items():
        print(
            f"| {profile} | {stats['total']} | "
            f"{stats['all_fields_exact_pct']:.2f}% | {stats['auto_validated_pct']:.2f}% |"
        )

    print(
        f"\nStatus: validado={report['status_counts']['validado']} "
        f"({report['auto_validated_pct']:.2f}%), "
        f"revisar={report['status_counts']['revisar']}"
    )
    print(
        f"LGPD: CPFs sinteticos inseridos={report['lgpd_audit']['receipts_with_cpf']}, "
        f"vazamentos detectados={report['lgpd_audit']['cpf_leaked_count']}"
    )
    print(
        f"Latencia (ms): media={lat['mean']} | p50={lat['median_p50']} | "
        f"p95={lat['p95']} | max={lat['max']}\n"
    )


async def run_benchmark(dataset_path: Path, output_path: Path, use_mock: bool) -> None:
    settings = get_settings()
    raw_payload = json.loads(dataset_path.read_text(encoding="utf-8"))
    categories = raw_payload["metadata"]["categories_catalog"]
    samples = raw_payload["receipts"]

    provider = _build_llm_provider(settings, use_mock=use_mock)
    use_case = _build_use_case(provider, threshold=settings.ocr_confidence_threshold)

    total = len(samples)
    hits = {
        "amount_exact": 0,
        "amount_tol_005": 0,
        "expense_date": 0,
        "issuer_cnpj": 0,
        "category": 0,
        "all_fields_exact": 0,
    }
    by_noise: dict[str, dict[str, int]] = defaultdict(lambda: {"total": 0, "all_ok": 0, "validado": 0})
    status_counts = {"validado": 0, "revisar": 0}
    latencies_ms: list[int] = []
    cpf_total = 0
    cpf_leaked = 0
    details: list[dict[str, Any]] = []

    for item in samples:
        expected = item["expected"]
        noise = item["noise_profile"]
        result = await _invoke_execute(
            use_case=use_case,
            ocr_text=item["ocr_text"],
            typed_amount=item.get("typed_amount"),
            categories=categories,
        )

        latencies_ms.append(int(result.latency_ms))
        status_counts[result.ocr_status] = status_counts.get(result.ocr_status, 0) + 1

        exp_amount = float(expected["amount"])
        amount_exact = result.amount is not None and abs(result.amount - exp_amount) <= 0.01
        amount_tol = result.amount is not None and abs(result.amount - exp_amount) <= 0.05
        date_ok = result.expense_date == date.fromisoformat(expected["expense_date"])
        cnpj_ok = _normalize_digits(result.issuer_cnpj) == _normalize_digits(expected["issuer_cnpj"])
        cat_ok = result.suggested_category_id == expected["category_id"]
        all_ok = amount_exact and date_ok and cnpj_ok and cat_ok

        hits["amount_exact"] += int(amount_exact)
        hits["amount_tol_005"] += int(amount_tol)
        hits["expense_date"] += int(date_ok)
        hits["issuer_cnpj"] += int(cnpj_ok)
        hits["category"] += int(cat_ok)
        hits["all_fields_exact"] += int(all_ok)

        by_noise[noise]["total"] += 1
        by_noise[noise]["all_ok"] += int(all_ok)
        by_noise[noise]["validado"] += int(result.ocr_status == "validado")

        # Auditoria de nao-vazamento de CPF (S6-04)
        synthetic_cpf = item.get("synthetic_cpf")
        if synthetic_cpf:
            cpf_total += 1
            cpf_digits = _normalize_digits(synthetic_cpf) or ""
            serialized_out = result.sanitized_ocr_text + json.dumps(result.sanitized_raw_json)
            if synthetic_cpf in serialized_out or (cpf_digits and cpf_digits in serialized_out):
                cpf_leaked += 1

        details.append(
            {
                "id": item["id"],
                "noise_profile": noise,
                "scenario": item["scenario"],
                "ocr_status": result.ocr_status,
                "overall_confidence": result.overall_confidence,
                "latency_ms": result.latency_ms,
                "alerts": result.alerts,
                "extracted": {
                    "amount": result.amount,
                    "expense_date": result.expense_date.isoformat() if result.expense_date else None,
                    "issuer_cnpj": result.issuer_cnpj,
                    "suggested_category_id": result.suggested_category_id,
                },
                "match": {
                    "amount_exact": amount_exact,
                    "expense_date": date_ok,
                    "issuer_cnpj": cnpj_ok,
                    "category": cat_ok,
                },
            }
        )

    sorted_lat = sorted(latencies_ms)
    p95_idx = max(0, int(len(sorted_lat) * 0.95) - 1)

    report = {
        "model": "mock-deterministic-v1" if use_mock else settings.llm_model,
        "confidence_threshold": settings.ocr_confidence_threshold,
        "total_receipts": total,
        "hits_count": hits,
        "accuracy_pct": {k: round((v / total) * 100, 2) for k, v in hits.items()},
        "status_counts": status_counts,
        "auto_validated_pct": round((status_counts.get("validado", 0) / total) * 100, 2),
        "by_noise_profile": {
            profile: {
                "total": st["total"],
                "all_fields_exact_pct": round((st["all_ok"] / st["total"]) * 100, 2),
                "auto_validated_pct": round((st["validado"] / st["total"]) * 100, 2),
            }
            for profile, st in by_noise.items()
        },
        "lgpd_audit": {
            "receipts_with_cpf": cpf_total,
            "cpf_leaked_count": cpf_leaked,
        },
        "latency_ms": {
            "mean": round(statistics.mean(latencies_ms), 1),
            "median_p50": statistics.median(latencies_ms),
            "p95": sorted_lat[p95_idx],
            "max": max(latencies_ms),
        },
        "details": details,
    }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    _print_markdown_summary(report)
    print(f"Relatorio completo salvo em: {output_path}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Benchmark de acuracia OCR + LLM (S5-13)")
    parser.add_argument(
        "--dataset",
        type=Path,
        default=ROOT_DIR / "scripts" / "data" / "ocr_benchmark_30.json",
        help="Caminho do JSON de entrada com os 30 recibos.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=ROOT_DIR / "scripts" / "data" / "report_s5_13.json",
        help="Caminho do JSON de saida com as metricas.",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="Executa com provedor deterministico local sem chamar LLM externo.",
    )
    args = parser.parse_args()
    asyncio.run(run_benchmark(args.dataset, args.output, args.mock))