from fastapi import APIRouter, FastAPI, Response

from app.infrastructure.settings import Settings
from app.main import create_app
from app.presentation.http import trip_schemas as contract


CONTRACT_SCHEMAS = (
    contract.TripCreate,
    contract.TripResponse,
    contract.TripListResponse,
    contract.CategoryTotal,
    contract.ReceiptResponse,
    contract.ExpenseCreate,
    contract.ExpenseUpdate,
    contract.ExpenseResponse,
    contract.ExpenseOcrResponse,
    contract.ExpenseOcrCorrectionInput,
    contract.TripDetailResponse,
    contract.TripClose,
    contract.TripSummary,
    contract.TripCloseResponse,
)

# operação → (método, caminho, status de sucesso, códigos de erro obrigatórios)
ROUTES = {
    "create_trip": ("post", "/trips", 201, {401, 403, 409, 422}),
    "list_trips": ("get", "/trips", 200, {401, 403, 422}),
    "get_trip": ("get", "/trips/{trip_id}", 200, {401, 403, 404}),
    "close_trip": ("patch", "/trips/{trip_id}/close", 200, {401, 403, 404, 409, 422}),
    "create_expense": ("post", "/trips/{trip_id}/expenses", 201, {401, 403, 404, 409, 422}),
    "get_expense_ocr": ("get", "/expenses/{expense_id}/ocr", 200, {401, 403, 404, 503}),
    "correct_expense_ocr": ("patch", "/expenses/{expense_id}/ocr", 200, {401, 403, 404, 409, 422}),
    "update_expense": ("patch", "/expenses/{expense_id}", 200, {401, 403, 404, 409, 422}),
    "delete_expense": ("delete", "/expenses/{expense_id}", 204, {401, 403, 404, 409}),
}


def contract_app() -> FastAPI:
    """Monta rotas vazias só com ENDPOINT_DOCS, como as rotas reais farão."""
    router = APIRouter(tags=["Viagens e despesas"])
    for name, (method, path, status_code, _) in ROUTES.items():
        async def endpoint():
            return Response(status_code=204)

        router.add_api_route(
            path,
            endpoint,
            methods=[method.upper()],
            status_code=status_code,
            name=name,
            **contract.ENDPOINT_DOCS[name],
        )
    app = FastAPI()
    app.include_router(router)
    return app


def test_every_contract_schema_has_an_example_that_validates():
    for model in CONTRACT_SCHEMAS:
        examples = model.model_config["json_schema_extra"]["examples"]
        assert examples, model.__name__
        for example in examples:
            model.model_validate(example)


def test_endpoint_docs_cover_every_route_of_the_epic():
    assert contract.ENDPOINT_DOCS.keys() == ROUTES.keys()
    for name, (_, _, _, errors) in ROUTES.items():
        docs = contract.ENDPOINT_DOCS[name]
        assert docs["summary"] and docs["description"], name
        assert errors <= docs["responses"].keys(), name


def test_swagger_shows_examples_and_error_bodies_for_each_route():
    schema = contract_app().openapi()
    components = schema["components"]["schemas"]

    for name, (method, path, status_code, errors) in ROUTES.items():
        operation = schema["paths"][path][method]
        assert operation["summary"] == contract.ENDPOINT_DOCS[name]["summary"]
        assert str(status_code) in operation["responses"], name
        for code in errors - {422}:
            error = operation["responses"][str(code)]
            assert error["description"], (name, code)
            body = error["content"]["application/json"]
            assert body["schema"]["$ref"].endswith("/ErrorResponse"), (name, code)
            assert body["example"]["detail"], (name, code)

    for model in CONTRACT_SCHEMAS:
        if model.__name__ in components:
            assert components[model.__name__]["examples"], model.__name__


def test_closed_trip_conflict_is_documented_on_every_write():
    for name in ("close_trip", "create_expense", "update_expense", "delete_expense"):
        conflict = contract.ENDPOINT_DOCS[name]["responses"][409]
        assert conflict["content"]["application/json"]["example"] == {
            "detail": "Viagem encerrada"
        }


def test_expense_update_rejects_empty_and_null_bodies():
    import pytest
    from pydantic import ValidationError

    for body in ({}, {"amount": None}):
        with pytest.raises(ValidationError):
            contract.ExpenseUpdate.model_validate(body)
    with pytest.raises(ValidationError):
        contract.ExpenseCreate.model_validate(
            {**contract.ExpenseCreate.model_config["json_schema_extra"]["examples"][0],
             "amount": "10.001"}
        )


def test_receipt_upload_routes_follow_s1_10_pattern():
    schema = create_app(Settings(
        jwt_secret="test-only-signing-key-with-at-least-32-bytes",
        _env_file=None,
    )).openapi()
    expected = {
        ("/uploads/receipts", "post"): {"401", "403", "422"},
        ("/uploads/receipts/read", "post"): {"401", "403", "404"},
    }
    for (path, method), codes in expected.items():
        operation = schema["paths"][path][method]
        assert operation["summary"]
        assert operation["security"] == [{"BearerAuth": []}]
        for code in codes:
            body = operation["responses"][code]["content"]["application/json"]
            assert body["schema"]["$ref"].endswith("/ErrorResponse")
            assert body["example"]["detail"]

    components = schema["components"]["schemas"]
    for name in ("ReceiptUploadRequest", "ReceiptUploadResponse",
                 "ReceiptReadRequest", "ReceiptReadResponse"):
        assert components[name].get("examples") or components[name].get("example"), name


def test_expense_create_accepts_payload_sent_by_mobile_app():
    """Corpo idêntico ao de mobile/src/travel/expense-service.ts (credly-web)."""
    import pytest
    from pydantic import ValidationError

    base = {
        "category_id": contract.FOOD_ID,
        "amount": "120.00",
        "expense_date": "2026-10-21",
    }
    with_receipt = contract.ExpenseCreate.model_validate(
        {**base, "object_key": contract.OBJECT_KEY, "has_receipt": True}
    )
    without_receipt = contract.ExpenseCreate.model_validate({**base, "has_receipt": False})
    assert with_receipt.object_key == contract.OBJECT_KEY
    assert without_receipt.object_key is None

    for inconsistent in (
        {**base, "has_receipt": True},
        {**base, "object_key": contract.OBJECT_KEY, "has_receipt": False},
    ):
        with pytest.raises(ValidationError, match="has_receipt"):
            contract.ExpenseCreate.model_validate(inconsistent)


def test_expense_response_exposes_ocr_status_at_root_for_mobile_app():
    example = contract.ExpenseResponse.model_config["json_schema_extra"]["examples"][0]
    assert example["ocr_status"] == example["receipt"]["ocr_status"] == "pendente"
    without_receipt = contract.ExpenseResponse.model_validate(
        {**example, "ocr_status": None, "receipt": None}
    )
    assert without_receipt.ocr_status is None


def test_openapi_declares_every_expense_ocr_and_payment_status_as_enums():
    """O cliente gera unions fechadas, inclusive para `revisao_aprovador`."""
    schemas = create_app(Settings(
        jwt_secret="test-only-signing-key-with-at-least-32-bytes",
        _env_file=None,
    )).openapi()["components"]["schemas"]

    assert schemas["ExpenseStatus"]["enum"] == [
        "registrada", "processando", "validado", "revisar", "revisao_aprovador",
        "aprovada", "rejeitada",
    ]
    assert schemas["ReceiptOcrStatus"]["enum"] == [
        "pendente", "processando", "concluido", "falhou", "erro",
    ]
    assert schemas["PaymentStatus"]["enum"] == ["pendente", "em_lote", "paga", "falhou"]
    assert schemas["ExpenseResponse"]["properties"]["status"]["$ref"].endswith("/ExpenseStatus")
    assert schemas["ExpenseOcrResponse"]["properties"]["status"]["$ref"].endswith("/ExpenseStatus")


def test_create_trip_documents_the_idempotency_contract_for_the_offline_app():
    operation = contract_app().openapi()["paths"]["/trips"]["post"]

    replay = operation["responses"]["200"]
    assert replay["content"]["application/json"]["schema"]["$ref"].endswith("/TripResponse")
    assert replay["headers"]["Idempotency-Replayed"]["schema"]["enum"] == ["true"]
    assert operation["responses"]["201"]
    conflict = operation["responses"]["409"]["content"]["application/json"]
    assert conflict["example"] == {"detail": "Chave de idempotência já usada com outros dados"}
    for promise in ("idempotency_key", "Idempotency-Replayed", "`201`", "`200`", "`409`", "`422`",
                    "docs/idempotencia-offline.md"):
        assert promise in operation["description"], promise

    field = contract.TripCreate.model_json_schema()["properties"]["idempotency_key"]
    assert {"type": "string", "format": "uuid"} in field["anyOf"]
    assert "reutilizado em toda repetição" in field["description"]
    assert "idempotency_key" in contract.TripCreate.model_config["json_schema_extra"]["examples"][0]
    assert "idempotency_key" not in contract.TripCreate.model_json_schema()["required"]


def test_receipt_upload_documents_that_the_object_key_belongs_to_the_collaborator():
    schema = create_app(Settings(
        jwt_secret="test-only-signing-key-with-at-least-32-bytes",
        _env_file=None,
    )).openapi()
    upload = schema["paths"]["/uploads/receipts"]["post"]
    assert "pertence ao colaborador" in upload["description"]
    assert "por colaborador" in schema["components"]["schemas"]["ReceiptUploadRequest"][
        "properties"]["idempotency_key"]["description"]
