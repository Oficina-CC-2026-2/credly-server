"""Códigos de máquina estáveis para erros de negócio da API.

Antes o app e o painel reconheciam "Comprovante duplicado" ou a data futura comparando o texto do
`detail`, que é para gente ler e pode mudar. Agora cada erro de negócio listado em `ApiErrorCode`
sai com um código estável, sem mudar o formato anterior:

- o corpo continua `{"detail": "<texto>"}` e ganha o campo `code`: `{"detail": "...", "code": "..."}`;
- a resposta traz o mesmo valor no cabeçalho `X-Error-Code` (útil onde o corpo não é lido).

Clientes que só leem `detail` seguem funcionando. O texto do `detail` não muda.
"""
from __future__ import annotations

from enum import Enum
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

ERROR_CODE_HEADER = "X-Error-Code"


class ApiErrorCode(str, Enum):
    """Valores estáveis do campo `code`. Acrescentar é compatível; renomear ou remover não é."""

    # Comprovantes e arquivos
    comprovante_duplicado = "comprovante_duplicado"  # 409: o mesmo arquivo (SHA-256) já está em outra despesa
    comprovante_ja_vinculado = "comprovante_ja_vinculado"  # 409: a chave do objeto já pertence a outra despesa
    arquivo_conteudo_invalido = "arquivo_conteudo_invalido"  # 422: o conteúdo não é JPEG, PNG ou PDF, ou não bate com o tipo
    arquivo_nao_encontrado = "arquivo_nao_encontrado"  # 422: o objeto não está no armazenamento
    # Datas da despesa
    data_futura = "data_futura"  # 422: data da despesa depois de hoje (fuso de São Paulo)
    data_anterior_ao_inicio_da_viagem = "data_anterior_ao_inicio_da_viagem"  # 422
    # Fluxo de aprovação
    envio_despesas_em_processamento = "envio_despesas_em_processamento"  # 409: encerrar com despesa em OCR ou revisão
    decisao_despesa_pendente = "decisao_despesa_pendente"  # 409: decidir a viagem com despesa corrigida/alertada sem decisão
    decisao_despesa_rejeitada = "decisao_despesa_rejeitada"  # 409: decidir a viagem com despesa rejeitada
    # Autenticação
    login_bloqueado = "login_bloqueado"  # 429: IP ou conta bloqueados após tentativas falhas (Retry-After)


class ApiError(BaseModel):
    """Corpo de erro de negócio: o `detail` de sempre mais o código estável."""

    detail: str = Field(description="Mensagem para leitura humana; pode mudar de texto.")
    code: ApiErrorCode | None = Field(
        default=None,
        description="Código estável do erro de negócio, para o cliente decidir o que fazer sem ler o texto.",
    )


class BusinessError(HTTPException):
    """`HTTPException` com código estável. Sem handler instalado, ainda sai o cabeçalho `X-Error-Code`."""

    def __init__(
        self,
        status_code: int,
        detail: str,
        code: ApiErrorCode,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(status_code, detail, headers={**(headers or {}), ERROR_CODE_HEADER: code.value})
        self.code = code


def install_error_codes(application: FastAPI) -> None:
    """Acrescenta `code` ao corpo dos `BusinessError` (o resto das respostas não muda)."""

    @application.exception_handler(BusinessError)
    async def business_error(request: Request, exc: BusinessError) -> JSONResponse:
        content: dict[str, Any] = {"detail": exc.detail, "code": exc.code.value}
        return JSONResponse(content, status_code=exc.status_code, headers=exc.headers)
