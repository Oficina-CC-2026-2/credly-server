"""Erros de negócio saem com código estável (corpo `code` e cabeçalho `X-Error-Code`), sem quebrar o `detail`."""
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.presentation.http.api_errors import (
    ERROR_CODE_HEADER,
    ApiError,
    ApiErrorCode,
    BusinessError,
    install_error_codes,
)


def _app(install: bool = True) -> TestClient:
    app = FastAPI()

    @app.get("/duplicado")
    def duplicado():
        raise BusinessError(409, "Comprovante duplicado", ApiErrorCode.comprovante_duplicado)

    @app.get("/bloqueado")
    def bloqueado():
        raise BusinessError(
            429, "Muitas tentativas. Tente novamente mais tarde.", ApiErrorCode.login_bloqueado,
            headers={"Retry-After": "30"},
        )

    if install:
        install_error_codes(app)
    return TestClient(app)


def test_body_keeps_detail_and_adds_the_code():
    response = _app().get("/duplicado")

    assert response.status_code == 409
    assert response.json() == {"detail": "Comprovante duplicado", "code": "comprovante_duplicado"}
    assert response.headers[ERROR_CODE_HEADER] == "comprovante_duplicado"


def test_other_headers_of_the_error_are_kept():
    response = _app().get("/bloqueado")

    assert response.status_code == 429
    assert response.headers["Retry-After"] == "30"
    assert response.json()["code"] == "login_bloqueado"


def test_without_the_handler_the_old_body_and_the_header_still_work():
    response = _app(install=False).get("/duplicado")

    assert response.json() == {"detail": "Comprovante duplicado"}
    assert response.headers[ERROR_CODE_HEADER] == "comprovante_duplicado"


def test_codes_are_stable_strings_equal_to_their_names():
    assert all(code.value == code.name for code in ApiErrorCode)
    assert ApiError(detail="x", code="data_futura").code is ApiErrorCode.data_futura
