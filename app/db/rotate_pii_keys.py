"""Rotação das chaves de cifra de CPF, telefone e chave PIX (LGPD).

    1. Gere a chave nova (32 bytes em base64 url-safe):
           python -c 'import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())'
    2. Coloque-a NA FRENTE de CREDLY_PII_ENCRYPTION_KEYS, mantendo as antigas:
           CREDLY_PII_ENCRYPTION_KEYS=k2:<chave nova>,k1:<chave antiga>
       e reinicie a API e os workers (eles passam a cifrar com k2 e ainda leem k1).
    3. Rode esta rotina (uma transação: ou regrava tudo ou nada):
           python -m app.db.rotate_pii_keys --dry-run     # só conta
           python -m app.db.rotate_pii_keys
    4. Só depois, tire a chave antiga do chaveiro.

A mesma rotina recalcula os índices cegos, então também serve depois de trocar
CREDLY_PII_BLIND_INDEX_KEY (nesse caso a troca e a rotina vêm juntas: até rodar, a
busca por CPF e chave PIX não encontra as linhas antigas).
Imprime só contagens, nunca valores.
"""
from __future__ import annotations

import argparse
import sys

from sqlalchemy import create_engine

from app.db.pii_encryption import rotate_keys
from app.infrastructure.field_encryption import FieldEncryptionError, get_field_cipher
from app.infrastructure.settings import get_settings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--dry-run", action="store_true", help="só conta, não grava")
    args = parser.parse_args(argv)

    try:
        cipher = get_field_cipher()
    except FieldEncryptionError as error:
        print(f"Erro: {error}", file=sys.stderr)
        return 2
    engine = create_engine(get_settings().sync_database_url, hide_parameters=True)
    try:
        with engine.begin() as connection:
            stats = rotate_keys(connection, cipher, dry_run=args.dry_run)
    except FieldEncryptionError as error:
        print(f"Erro: {error}. Nada foi alterado.", file=sys.stderr)
        return 1
    finally:
        engine.dispose()
    modo = "simulação (nada gravado)" if args.dry_run else "gravado"
    print(f"Chave ativa: {cipher.active_key_id} | {modo} | {stats.as_dict()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
