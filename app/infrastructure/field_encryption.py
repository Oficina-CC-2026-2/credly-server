"""Cifra autenticada por campo (LGPD) e índice cego para CPF, telefone e chave PIX.

Formato guardado no banco, texto puro:

    enc:v1:<id da chave>:<base64url(nonce de 12 bytes || texto cifrado || tag)>

- AES-256-GCM. O nonce é aleatório a cada gravação, então o mesmo CPF gera
  textos cifrados diferentes (quem lê o banco não vê quem repete).
- O "contexto" (ex.: ``user.cpf``) entra como dado autenticado: um texto cifrado
  copiado de uma coluna para outra deixa de decifrar.
- A chave vem do ambiente (``CREDLY_PII_ENCRYPTION_KEYS``), nunca do código nem do
  banco. É um chaveiro ``id:chave,id:chave``: a primeira cifra, todas decifram.
  Rotação: coloque a chave nova na frente, rode ``python -m app.db.rotate_pii_keys``
  (regrava tudo com a chave nova) e só depois tire a antiga do chaveiro.
- Busca e unicidade: o texto cifrado não serve para ``WHERE``. O índice cego é um
  HMAC-SHA256 (``CREDLY_PII_BLIND_INDEX_KEY``, chave diferente da de cifra) do valor
  normalizado; compare ``coluna_blind_index == blind_index(...)``.

Em ``development`` e ``test`` sem chave configurada vale uma chave de desenvolvimento
pública (só para o ambiente local subir e os testes rodarem). Em ``production`` sem
chave a aplicação recusa subir e qualquer uso da cifra falha.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import logging
import os
import re
from dataclasses import dataclass, field
from threading import Lock

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

PREFIX = "enc:v1:"
KEY_BYTES = 32
NONCE_BYTES = 12
_KEY_ID = re.compile(r"[A-Za-z0-9_-]{1,16}")

# Chaves públicas, só para development/test. Nunca valem em production.
DEVELOPMENT_ENCRYPTION_KEYS = "dev:ZGV2LW9ubHktcGlpLWtleS1ub3QtYS1zZWNyZXQtMDA="
DEVELOPMENT_BLIND_INDEX_KEY = "ZGV2LW9ubHktYmxpbmQtaW5kZXgtbm90LXNlY3JldC0="  # gitleaks:allow (chave pública de desenvolvimento)

logger = logging.getLogger("credly.security")


class FieldEncryptionError(Exception):
    """Base dos erros de cifra de campo. As mensagens nunca trazem chave nem valor."""


class FieldEncryptionNotConfigured(FieldEncryptionError):
    """Sem chave configurada em production."""


class FieldDecryptionError(FieldEncryptionError):
    """Texto cifrado inválido, adulterado, de outro campo ou de uma chave que saiu do chaveiro."""


def _decode_key(raw: str) -> bytes:
    text = raw.strip()
    try:
        key = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError):
        raise ValueError("chave não é base64 url-safe válido") from None
    if len(key) != KEY_BYTES:
        raise ValueError(f"chave precisa ter {KEY_BYTES} bytes depois de decodificada")
    return key


def parse_keyring(raw: str) -> list[tuple[str, bytes]]:
    """``"id2:chave,id1:chave"`` -> ``[("id2", bytes), ("id1", bytes)]`` (a primeira é a ativa)."""
    keys: list[tuple[str, bytes]] = []
    for position, item in enumerate(part for part in raw.split(",") if part.strip()):
        key_id, separator, material = item.strip().partition(":")
        if not separator or not _KEY_ID.fullmatch(key_id):
            raise ValueError(
                f"item {position + 1} do chaveiro fora do formato id:chave "
                "(id com até 16 letras, números, '-' ou '_')"
            )
        if any(key_id == existing for existing, _ in keys):
            raise ValueError(f"id de chave repetido no chaveiro: {key_id}")
        try:
            keys.append((key_id, _decode_key(material)))
        except ValueError as error:
            raise ValueError(f"chave '{key_id}' inválida: {error}") from None
    if not keys:
        raise ValueError("chaveiro vazio")
    return keys


def is_encrypted(value: object) -> bool:
    """Valor no formato cifrado (prefixo, id da chave e carga). Não prova que decifra."""
    if not isinstance(value, str) or not value.startswith(PREFIX):
        return False
    parts = value[len(PREFIX):].split(":", 1)
    return len(parts) == 2 and _KEY_ID.fullmatch(parts[0]) is not None and bool(parts[1])


def normalize_for_index(context: str, value: str) -> str:
    """Forma canônica usada no índice cego: 'cpf' só dígitos, o resto sem espaços e em minúsculas."""
    text = value.strip()
    if context.endswith(".cpf"):
        return re.sub(r"\D", "", text)
    return text.casefold()


@dataclass(frozen=True)
class FieldCipher:
    keys: tuple[tuple[str, bytes], ...] = field(repr=False)
    blind_index_key: bytes = field(repr=False)

    def __post_init__(self) -> None:
        if not self.keys:
            raise ValueError("chaveiro vazio")

    @property
    def active_key_id(self) -> str:
        return self.keys[0][0]

    def _key(self, key_id: str) -> bytes | None:
        for candidate_id, key in self.keys:
            if candidate_id == key_id:
                return key
        return None

    def encrypt(self, plaintext: str, *, context: str) -> str:
        key_id, key = self.keys[0]
        nonce = os.urandom(NONCE_BYTES)
        sealed = AESGCM(key).encrypt(nonce, plaintext.encode("utf-8"), context.encode("utf-8"))
        payload = base64.urlsafe_b64encode(nonce + sealed).decode("ascii")
        return f"{PREFIX}{key_id}:{payload}"

    def decrypt(self, token: str, *, context: str) -> str:
        if not is_encrypted(token):
            raise FieldDecryptionError("valor não está no formato cifrado")
        key_id, _, payload = token[len(PREFIX):].partition(":")
        key = self._key(key_id)
        if key is None:
            raise FieldDecryptionError(f"chave '{key_id}' não está no chaveiro")
        try:
            raw = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
            if len(raw) <= NONCE_BYTES:
                raise ValueError
            plain = AESGCM(key).decrypt(raw[:NONCE_BYTES], raw[NONCE_BYTES:], context.encode("utf-8"))
            return plain.decode("utf-8")
        except (InvalidTag, ValueError, binascii.Error):
            raise FieldDecryptionError("texto cifrado inválido ou de outro campo") from None

    def key_id_of(self, token: str) -> str | None:
        if not is_encrypted(token):
            return None
        return token[len(PREFIX):].partition(":")[0]

    def blind_index(self, value: str, *, context: str) -> str:
        message = f"{context}\x00{normalize_for_index(context, value)}".encode("utf-8")
        return hmac.new(self.blind_index_key, message, hashlib.sha256).hexdigest()


def build_cipher(encryption_keys: str, blind_index_key: str) -> FieldCipher:
    return FieldCipher(tuple(parse_keyring(encryption_keys)), _decode_key(blind_index_key))


_lock = Lock()
_cipher: FieldCipher | None = None
_warned_development_key = False


def cipher_from_settings(settings: object) -> FieldCipher:
    """Monta a cifra com as chaves do ambiente; em production, sem chave, recusa."""
    global _warned_development_key
    keys = getattr(settings, "pii_encryption_keys", None)
    blind = getattr(settings, "pii_blind_index_key", None)
    keys_text = keys.get_secret_value().strip() if keys is not None else ""
    blind_text = blind.get_secret_value().strip() if blind is not None else ""
    if keys_text and blind_text:
        return build_cipher(keys_text, blind_text)
    if getattr(settings, "environment", "production") == "production":
        raise FieldEncryptionNotConfigured(
            "Configure CREDLY_PII_ENCRYPTION_KEYS e CREDLY_PII_BLIND_INDEX_KEY "
            "(docs/lgpd/S6-03-mapa-de-dados.md, seção Operação)"
        )
    if keys_text or blind_text:
        raise FieldEncryptionNotConfigured(
            "Configure CREDLY_PII_ENCRYPTION_KEYS e CREDLY_PII_BLIND_INDEX_KEY juntas "
            "(ou nenhuma delas, só fora de production)"
        )
    if getattr(settings, "environment", None) == "development" and not _warned_development_key:
        _warned_development_key = True
        logger.warning(
            "CPF, telefone e chave PIX cifrados com a chave de desenvolvimento (pública): "
            "defina CREDLY_PII_ENCRYPTION_KEYS e CREDLY_PII_BLIND_INDEX_KEY."
        )
    return build_cipher(DEVELOPMENT_ENCRYPTION_KEYS, DEVELOPMENT_BLIND_INDEX_KEY)


def get_field_cipher() -> FieldCipher:
    """Cifra do processo, montada na primeira necessidade a partir de ``get_settings()``."""
    global _cipher
    if _cipher is None:
        with _lock:
            if _cipher is None:
                from app.infrastructure.settings import get_settings

                _cipher = cipher_from_settings(get_settings())
    return _cipher


def set_field_cipher(cipher: FieldCipher | None) -> None:
    """Troca a cifra do processo (testes e ferramenta de rotação). ``None`` volta a ler o ambiente."""
    global _cipher
    with _lock:
        _cipher = cipher
