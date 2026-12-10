# S6-02 | Isolamento dos endpoints novos

Base verificada em 13/11/2026, `Prototipo_Final` no commit `7518dcd7ac7724ea90abdb5cbde492aa0e2d1ff1`. Essa branch contém OCR, aprovação da S5-08 e dashboard do gestor S6-06. A `merge-Sprint-4` ainda não contém todos esses endpoints. O PR fica direcionado ao protótipo integrado e precisa ser levado à linha oficial quando o time integrar as dependências. A API global S6-16 da Onda 2 está em outro PR e não é pré-requisito deste cartão.

## Cenários novos

`tests/test_s6_02_endpoint_isolation.py` reutiliza as fixtures S5-03/S5-04. As chamadas usam JWT assinado com segredo sintético e usam a validação de autenticação e autorização da aplicação. A sessão SQL utiliza a role `api_user` com RLS. MongoDB é real, com coleção exclusiva por cenário. As identidades e valores são sintéticos.

| Cenário | Evidência esperada |
| --- | --- |
| OCR do próprio tenant | Admin recebe campos estruturados, sem texto bruto ou referência Mongo. |
| OCR de outro tenant | ID conhecido de outro tenant devolve 404. |
| Referência Mongo de A colocada em nota B | Leitura autorizada de B rejeita a referência inconsistente com 503 e não revela extração de A. |
| Correção por outro tenant ou outro dono | 404 e valores/status intactos. O dono consegue corrigir como controle positivo. |
| Aprovação de viagem de outro tenant | Listagem não contém a viagem; detalhe, aprovação e rejeição são negados. Status e auditoria permanecem intactos. |
| Aprovação do próprio tenant | Controle positivo confirma a decisão e registra o evento no MongoDB do tenant. |
| Dashboard do gestor | Alterar valores de B não altera métricas de A. Query tenant_id não muda o escopo do token. B recebe seus próprios valores. |
| Sessão após consultas entre tenants | Role segue api_user e recursos de B são invisíveis na consulta SQL de A. |

A comparação de previsões normaliza a ordem por ID e a representação de timezone do timestamp, pois a API gera os objetos na primeira consulta e relê os dados na seguinte. Valores, identificadores e conteúdo das métricas continuam sendo comparados.

## Ajustes necessários para executar a integração

O `uv.lock` não continha dependências já declaradas no projeto, e `uv sync --locked` falhou. O lock foi regenerado mantendo os pacotes existentes e acrescentando as dependências faltantes do worker.

O grafo de migrations tinha três heads, impedindo `alembic upgrade head`. A migration de merge `p7f62b96c4e0` une as três pontas sem alterar tabelas. O teste de downgrade agora escolhe a revisão anterior explicitamente para suportar esse grafo.

## Execução

Use apenas bancos efêmeros, com configurações explícitas para PostgreSQL, MongoDB e Redis. A aplicação conecta como `api_user` (`CREDLY_APP_DATABASE_URL`); o dono (`CREDLY_DATABASE_URL`) só aplica as migrations, roda o seed e cria os dados dos cenários. O `alembic upgrade head` define a senha do `api_user` a partir da URL da aplicação.

```bash
docker run -d --name credly-rls-pg -p 127.0.0.1:55432:5432 -e POSTGRES_USER=credly \
  -e POSTGRES_PASSWORD=owner-test -e POSTGRES_DB=credly postgres:16-alpine
docker run -d --name credly-rls-mongo -p 127.0.0.1:55417:27017 mongo:7-jammy
docker run -d --name credly-rls-redis -p 127.0.0.1:55379:6379 redis:7-alpine

export CREDLY_DATABASE_URL='postgresql+asyncpg://credly:owner-test@127.0.0.1:55432/credly'
export CREDLY_APP_DATABASE_URL='postgresql+asyncpg://api_user:app-test@127.0.0.1:55432/credly'
export CREDLY_MONGO_URL='mongodb://127.0.0.1:55417' CREDLY_REDIS_URL='redis://127.0.0.1:55379/0'
export S503_REAL_DATABASES=1

uv sync --locked
uv run --no-sync alembic upgrade head
uv run --no-sync python -m app.db.seed
uv run --no-sync pytest -q tests/test_s6_02_endpoint_isolation.py tests/test_rls_postgres_real.py
```

Sem a opção de bancos reais, os quatro cenários desta página e os de `tests/test_rls_postgres_real.py` (login, usuários, convites e redefinição de senha como `api_user`) são pulados. Isso não equivale a isolamento verificado. `tests/test_rls_all_sessions.py` roda sempre e não precisa de banco: falha se algum engine for criado fora de `app/db/session.py` ou se uma rota registrada alcançar uma sessão sem RLS.
