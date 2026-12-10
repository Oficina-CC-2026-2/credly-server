"""Coluna de texto cifrada de forma transparente (LGPD: CPF, telefone e chave PIX).

Quem usa o modelo continua lendo e gravando texto puro (``user.cpf = "..."``); o banco
só vê ``enc:v1:...`` (ver ``app.infrastructure.field_encryption``).

Cuidados:
- Não filtre pela coluna (``User.cpf == x``): cada gravação gera um texto cifrado
  diferente. Busque pelo índice cego (``User.cpf_blind_index``).
- Valor ainda em texto puro (linha anterior à migração, ou inserida por SQL direto)
  é devolvido como está, para a leitura não quebrar no meio de uma implantação.
  A migração e ``python -m app.db.rotate_pii_keys`` cifram o que sobrar.
"""
from sqlalchemy import Text
from sqlalchemy.types import TypeDecorator

from app.infrastructure.field_encryption import get_field_cipher, is_encrypted


class EncryptedString(TypeDecorator):
    impl = Text
    cache_ok = True

    def __init__(self, context: str) -> None:
        super().__init__()
        self.context = context

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        return get_field_cipher().encrypt(str(value), context=self.context)

    def process_result_value(self, value, dialect):
        if value is None or not is_encrypted(value):
            return value
        return get_field_cipher().decrypt(value, context=self.context)
