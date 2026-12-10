"""Contexto RLS autenticado para testes que rodam SQL como `api_user` numa conexão do DONO.

Alguns testes de migração e de rotação de chaves simulam a aplicação com `SET LOCAL ROLE api_user` numa
conexão do dono do schema, para provar que o código passa pelo RLS forçado. Desde a migração `v3c7e1a9d5b2`
um `set_config('app.current_tenant', ...)` solto não vale mais (é o ataque que o RLS endurecido fecha): a
conexão precisa da prova que o hook de checkout da aplicação envia (`app.rls_pin`). `pin_scope` envia a mesma
prova, presa ao backend da conexão e válida só até o fim da transação.
"""
from sqlalchemy import text

from app.db.rls_context import PIN_GUC, SCOPE_SYSTEM, process_key, proof


def pin_scope(executor, scope: str = SCOPE_SYSTEM, value: str = "") -> None:
    """Fixa o contexto da conexão de `executor` (Session ou Connection) como a aplicação faz no checkout.

    `system` (padrão) é o escopo dos jobs: lista os tenants e escolhe o tenant com `app.current_tenant`.
    """
    pid = executor.execute(text("SELECT pg_backend_pid()")).scalar_one()
    executor.execute(text("SELECT set_config(:guc, :proof, true)"),
                     {"guc": PIN_GUC, "proof": proof(process_key(), scope, pid, value)})
