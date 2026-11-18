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

Use apenas bancos efêmeros, com configurações explícitas para PostgreSQL, MongoDB e Redis. Aplique as migrations e o seed.

```bash
uv sync --locked
uv run --no-sync alembic upgrade head
uv run --no-sync python -m app.db.seed
S503_REAL_DATABASES=1 uv run --no-sync pytest -q tests/test_s6_02_endpoint_isolation.py
```

Sem a opção de bancos reais, os quatro cenários novos são pulados. Isso não equivale a isolamento verificado. A execução local final dos quatro cenários passou com PostgreSQL 16, MongoDB 7 e Redis 7. O teste de migration e a suíte nova juntos passaram em cinco testes.

## CI pendente

A credencial OAuth disponível recusou a publicação de workflows na Onda 2 por ausência do escopo workflow. O patch `docs/s6-02-ci.patch` contém o job com os serviços reais e o gatilho para esta base, pronto para ser aplicado por uma credencial autorizada.

```bash
git apply docs/s6-02-ci.patch
```

Depois de publicar o workflow, confira o job e registre seu link antes de considerar cumprido o critério “testes rodam no CI”. A suíte existente só dispara para main/develop e não sobe MongoDB.

## Limites

O teste usa transporte ASGI em processo, com autenticação JWT real e consultas reais nos dois bancos. Não usa navegador, aparelho ou dados de cliente. O pipeline real do worker e a homologação funcional permanecem entregas separadas.

## Resultados finais

- Instalação reproduzível com lockfile corrigido passou.
- Upgrade das migrations e seed de teste passaram.
- Seleção prevista no job, com S1-08 e S6-02: **21 testes passaram**.
- Regressão completa: **474 passaram e 2 falharam**. As falhas são dos testes existentes em `tests/test_s6_07_seed_password.py`, que esperam a recusa de senha fraca em produção. O código de seed da base não faz essa recusa. Nenhum arquivo de seed foi alterado nesta tarefa. A correção deve ser alinhada com a S6-07.
- `git diff --check` e `git apply --check docs/s6-02-ci.patch` passaram.
- Execução da S6-02 em CI permanece pendente de credencial com permissão para publicar workflows. Não foi declarado aceite completo da história.
