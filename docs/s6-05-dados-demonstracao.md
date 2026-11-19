# S6-05 · Dados de demonstração

## O que tem no pacote

| Arquivo (caminho no `credly-server`) | O que é |
|---|---|
| `app/db/seed_demo.py` | o seed da S6-05 |
| `tests/test_s6_05_seed_demo.py` | 4 testes: 2 tenants / 6 meses, idempotência, sem dado pessoal real, determinismo |

Os dois arquivos são novos e não alteram nada do que já existe. O `app/db/seed.py` (Empresa A/B dos testes de isolamento) continua igual, e os dois seeds convivem.

## Como aplicar no repositório

```bash
git checkout merge-Sprint-4 && git pull
git checkout -b feat/S6-05-dados-demonstracao
# copie os 2 arquivos para os caminhos da tabela acima
uv run --no-sync pytest tests/test_s6_05_seed_demo.py -q
git add app/db/seed_demo.py tests/test_s6_05_seed_demo.py
git commit -m "feat(S6-05): seed de demonstração com 2 tenants e 6 meses de viagens"
git push -u origin feat/S6-05-dados-demonstracao
```

## Como rodar

```bash
# local (usa CREDLY_DATABASE_URL do .env)
uv run --no-sync python -m app.db.seed_demo

# no Docker Compose
docker compose exec api uv run --no-sync python -m app.db.seed_demo

# opções
python -m app.db.seed_demo --dry-run              # só mostra o resumo, não grava
python -m app.db.seed_demo --reset                # apaga os 2 tenants DEMO e recria
python -m app.db.seed_demo --referencia 2026-11-18
```

Rode depois do `alembic upgrade head`, com o mesmo usuário dono do banco que o `seed.py` usa (o `credly` do Docker). Pelo usuário `api_user`, o RLS bloqueia a gravação.

## O que ele cria

| | Aurora Engenharia (DEMO) | Boreal Consultoria (DEMO) |
|---|---|---|
| Usuários | 1 admin, 2 financeiros, 8 colaboradores | 1 admin, 1 financeiro, 6 colaboradores |
| Viagens encerradas | 60 | 42 |
| Despesas (cada uma com nota) | 554 | 405 |
| Política | Política Padrão do projeto (S3-14) | idem |

- São os 6 meses anteriores ao mês da execução. Rodando em novembro, vai de maio a outubro. Os gastos sobem ao longo dos meses, o que dá algo para a previsão da S6-13 mostrar.
- Categorias: as 5 padrão mais **"Passagem aérea"**.
- `policy_status` e `policy_reasons` vêm do motor de políticas real (`app.modules.policies.engine.evaluate`). Cerca de 4% das despesas saem como **alerta**, o que dá alertas para a tela de Detalhe (S5-10).
- Cada despesa tem um `Receipt` com `ocr_status = concluido` e `object_key = <tenant_id>/receipts/<expense_id>.jpg`.

**Logins** (senha `Credly@Demo2026`, que pode ser trocada pela variável `CREDLY_SEED_DEMO_PASSWORD`):
`admin@aurora.example.com`, `financeiro1@aurora.example.com`, `colaborador@aurora.example.com`, e os mesmos três com `boreal.example.com`.

## Critérios de aceite

- [x] **2 tenants com usuários, política e 6 meses de viagens encerradas**
- [ ] **...e aprovadas**: depende da S5-07/S5-08 (ver pendências)
- [x] **Roda com um comando e pode ser repetido sem duplicar.** Os IDs são uuid5 fixos e a semente é fixa. Testado no Postgres 16: rodar 2×, rodar em outro mês e rodar o `--reset` dão as mesmas contagens.
- [x] **Nenhum dado pessoal real.** Os nomes são combinações aleatórias, os e-mails usam `example.com` (domínio reservado) e o CPF/CNPJ é gerado com DV válido, mas sem titular.

## Pendências e combinados com o time

1. **Aprovação (S5-07/S5-08 + S6-06).** Quando `Trip` tiver `submitted_at`/`decided_at` (migration da S6-06, sobre a S5-08), o seed preenche sozinho: as 4 viagens enviadas mais recentemente de cada tenant ficam `aguardando_aprovacao`, cerca de 1 em cada 10 das demais fica `rejeitada` (escolhida pelo id, sem mudar o restante dos dados) e o resto `aprovada`. O envio é o instante de encerramento já gerado e a decisão, o instante de aprovação. Sem esses campos, as viagens continuam `encerrada`.
2. **Imagens das notas (Renato, S5-10, e Artur, S6-07).** O `object_key` aponta para arquivos que não existem no MinIO/S3, então a URL pré-assinada vai dar 404 na tela de Detalhe. Se a demo precisar mostrar a imagem, dá para subir uma imagem genérica de nota para cada chave.
3. **Mongo/OCR (Pignata, S5-03).** Quando o JSON do OCR passar a ser salvo no Mongo, dá para preencher o `mongo_ref_id` com um documento fictício.
