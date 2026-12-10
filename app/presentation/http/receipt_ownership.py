"""Dono do objeto da nota no armazenamento, sem coluna nova.

O problema (S6-01, recomendação 2): a chave do objeto era `<tenant>/receipts/<idempotency_key>.<ext>`.
Um colaborador que soubesse a `idempotency_key` de outro do mesmo tenant gerava a URL de envio da chave
dele e sobrescrevia a nota; e `POST /trips/{id}/expenses` aceitava qualquer `object_key` com o prefixo do
tenant, então ele também podia vincular à própria despesa o arquivo que o outro enviou.

A solução mantém o formato da chave (`<tenant>/receipts/<uuid v4>.<ext>`, que a leitura, o OCR, o seed e o
app já esperam) e põe o dono DENTRO do UUID, assinado:

    uuid = nonce (8 bytes) + tag (8 bytes)        # versão 4 e variante forçadas: 60 + 62 bits livres
    tag  = HMAC-SHA256(subchave, "tag" | tenant | colaborador | nonce)[:8]

Só quem tem o segredo do servidor cria um par (nonce, tag) válido para um colaborador, então:

1. o servidor monta o UUID com o `user_id` do token: o colaborador B, mesmo com a `idempotency_key` de A,
   recebe outra chave (o nonce e a tag mudam com o colaborador), nunca a de A;
2. na hora de vincular um objeto a uma despesa, `object_key_belongs_to` confere a tag com o `user_id` de
   quem pede: B não vincula o objeto de A mesmo conhecendo a chave inteira (ela não "pertence" a B).

Com `idempotency_key`, o nonce é derivado (HMAC) de (tenant, colaborador, chave): o mesmo colaborador com a
mesma chave recebe sempre a mesma `object_key` (repetição da fila offline). Sem a chave, o nonce é aleatório.

Alternativas avaliadas: (a) `user_id` no caminho (`<tenant>/receipts/<user_id>/<uuid>`) é a mais simples de
auditar, mas obriga a mudar a regex de leitura em `app/core/object_storage.py` e quebra o formato que o app
e o seed já usam; (b) registrar o dono no banco exige coluna ou tabela nova (migração), e o objeto nasce
antes de existir o `Receipt`, então ainda precisaria de uma tabela de envios. A tag assinada fecha as duas
pontas sem estado novo.

Compatibilidade: comprovantes já registrados continuam lidos pela `object_key` guardada (a leitura confere o
dono pela viagem, não pela chave). Só NOVOS vínculos exigem a chave no formato novo: um objeto enviado antes
desta correção e ainda não vinculado precisa ser reenviado (peça uma URL nova com a mesma `idempotency_key`
e envie o arquivo de novo). O segredo é o `object_storage_secret_key` das configurações; trocá-lo invalida
só os envios ainda não vinculados (os vinculados seguem legíveis).
"""
import hashlib
import hmac
import os
import re
from uuid import UUID

from fastapi import HTTPException, Request, status

from app.domain.auth import AuthenticatedUser

_DOMAIN = b"credly/receipt-object-owner/v1"
_NONCE_BYTES = 8

NOT_OWNER_DETAIL = (
    "Chave da nota inválida para este colaborador. Peça uma nova em POST /uploads/receipts "
    "e envie o arquivo de novo"
)


def _subkey(secret: str) -> bytes:
    """Subchave só deste uso: o segredo do armazenamento nunca assina outra coisa diretamente."""
    return hmac.new(secret.encode(), _DOMAIN, hashlib.sha256).digest()


def _mac(subkey: bytes, purpose: bytes, tenant_id: UUID, user_id: UUID, data: bytes) -> bytes:
    return hmac.new(
        subkey, purpose + b"|" + tenant_id.bytes + user_id.bytes + data, hashlib.sha256
    ).digest()


def _object_id(subkey: bytes, tenant_id: UUID, user_id: UUID, nonce: bytes) -> UUID:
    """UUID v4 com o nonce na primeira metade e a tag do dono na segunda."""
    head = bytearray(nonce)
    head[6] = (head[6] & 0x0F) | 0x40  # versão 4 (o byte 6 do UUID cai dentro do nonce)
    tag = bytearray(_mac(subkey, b"tag", tenant_id, user_id, bytes(head))[:8])
    tag[0] = (tag[0] & 0x3F) | 0x80  # variante RFC 4122 (o byte 8 do UUID é o primeiro da tag)
    return UUID(bytes=bytes(head) + bytes(tag))


def new_receipt_object_id(
    secret: str, tenant_id: UUID, user_id: UUID, operation_key: UUID | None = None
) -> UUID:
    """Identificador do objeto de um envio do colaborador, para `create_receipt_upload(object_id=...)`.

    Com `operation_key` (a `idempotency_key` da fila offline) o resultado é determinístico por
    (tenant, colaborador, chave); sem ela, é novo a cada chamada.
    """
    subkey = _subkey(secret)
    if operation_key is None:
        nonce = os.urandom(_NONCE_BYTES)
    else:
        nonce = _mac(subkey, b"nonce", tenant_id, user_id, operation_key.bytes)[:_NONCE_BYTES]
    return _object_id(subkey, tenant_id, user_id, nonce)


def object_key_belongs_to(secret: str, tenant_id: UUID, user_id: UUID, object_key: str) -> bool:
    """True só se a chave é do formato do servidor, do tenant e foi emitida para este colaborador.

    Chaves antigas (sem tag), de outro colaborador, de outro tenant ou montadas à mão dão False.
    """
    match = _key_pattern(tenant_id).fullmatch(object_key)
    if match is None:
        return False
    object_id = UUID(match.group("object_id"))
    expected = _object_id(_subkey(secret), tenant_id, user_id, object_id.bytes[:_NONCE_BYTES])
    return hmac.compare_digest(expected.bytes, object_id.bytes)


def _key_pattern(tenant_id: UUID) -> re.Pattern[str]:
    return re.compile(
        rf"{re.escape(str(tenant_id))}/receipts/"
        r"(?P<object_id>[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12})"
        r"\.(?:jpg|png|pdf)"
    )


def receipt_owner_secret(request: Request) -> str:
    return request.app.state.settings.object_storage_secret_key.get_secret_value()


def require_receipt_owner(request: Request, user: AuthenticatedUser, object_key: str) -> None:
    """422 se a `object_key` não foi emitida para este colaborador (usar ao vincular objeto à despesa).

    A mesma resposta vale para a chave de outro colaborador, chave antiga e chave inventada: quem
    pergunta não descobre se o objeto de outra pessoa existe.
    """
    if not object_key_belongs_to(receipt_owner_secret(request), user.tenant_id, user.id, object_key):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, NOT_OWNER_DETAIL)
