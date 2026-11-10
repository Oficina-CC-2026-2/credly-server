"""Módulo de OCR assíncrono para leitura de comprovantes (S5-01)."""

from app.modules.ocr.worker import (
    OCR_QUEUE_KEY,
    celery_app,
    configure_ocr_worker,
    enqueue_receipt_ocr,
    extract_text,
    get_enqueued_jobs,
    preprocess_image,
    process_receipt_ocr,
)

__all__ = [
    "OCR_QUEUE_KEY",
    "celery_app",
    "configure_ocr_worker",
    "enqueue_receipt_ocr",
    "extract_text",
    "get_enqueued_jobs",
    "preprocess_image",
    "process_receipt_ocr",
]
