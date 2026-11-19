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
| Viagens enviadas (aguardando, aprovadas ou rejeitadas) | 60 | 42 |
| Viagens abertas | 2 | 2 |
| Despesas (cada uma com nota) | 560 | 411 |
| Política | Política Padrão do projeto (S3-14) | idem |

- São os 6 meses anteriores ao mês da execução. Rodando em novembro, vai de maio a outubro. Os gastos sobem ao longo dos meses, o que dá algo para a previsão da S6-13 mostrar.
- Categorias: as 5 padrão mais **"Passagem aérea"**.
- `policy_status` e `policy_reasons` vêm do motor de políticas real (`app.modules.policies.engine.evaluate`). Cerca de 4% das despesas saem como **alerta**, o que dá alertas para a tela de Detalhe (S5-10).
- Cada despesa tem um `Receipt` com `ocr_status = concluido` e `object_key = <tenant_id>/receipts/<expense_id>.jpg`.

**Logins** (senha `Credly@Demo2026`, que pode ser trocada pela variável `CREDLY_SEED_DEMO_PASSWORD`):
`admin@aurora.example.com`, `financeiro1@aurora.example.com`, `colaborador@aurora.example.com`, e os mesmos três com `boreal.example.com`.

## Critérios de aceite

- [x] **2 tenants com usuários, política e 6 meses de viagens encerradas**
- [x] **...e aprovadas**: as viagens usam o fluxo real de aprovação (ver "Aprovação" abaixo)
- [x] **Roda com um comando e pode ser repetido sem duplicar.** Os IDs são uuid5 fixos e a semente é fixa. Testado no Postgres 16: rodar 2×, rodar em outro mês e rodar o `--reset` dão as mesmas contagens.
- [x] **Nenhum dado pessoal real.** Os nomes são combinações aleatórias, os e-mails usam `example.com` (domínio reservado) e o CPF/CNPJ é gerado com DV válido, mas sem titular.

## Aprovação (S5-07/S5-08/S5-14)

Os seeds (`app.db.seed` para Empresa A/B e `app.db.seed_demo` para Aurora/Boreal) gravam as viagens no modelo real do fluxo, nunca no formato legado `encerrada` + `approval_status`:

| `Trip.status` | Como fica | Despesas |
|---|---|---|
| `aguardando_aprovacao` | `submitted_at` preenchido, sem decisão. Aparece na fila `GET /approvals/trips` e no dashboard. Aurora/Boreal: as 4 enviadas mais recentemente; Empresa A: 2; Empresa B: 1 | `registrada` |
| `aprovada` | `submitted_at`, `decided_at` e `decided_by_user_id` (admin do tenant) | todas `aprovada` |
| `rejeitada` | igual à aprovada, mais `rejection_reason`. Aurora/Boreal: cerca de 1 em cada 10 das decididas (escolhida pelo id); Empresa A/B: 1 cada | a maior despesa `rejeitada`, as outras `aprovada` |
| `aberta` | sem `end_date` nem envio. Aurora/Boreal: 2 por tenant; Empresa A/B: 1 por tenant | `registrada` |

As colunas legadas `approval_status`, `closed_at` e `approved_at` continuam existindo e o fluxo ainda as grava como espelho (`close_trip` e a decisão); os seeds gravam o mesmo espelho, mas nada mais as lê. A fonte da verdade é `Trip.status` com `submitted_at`/`decided_at`. Bancos que já tinham viagens no formato legado são convertidos pela migration `s1d06fa3b7e5`.

Notificações in-app (opcional, `python -m app.db.seed_notifications`): grava na coleção Mongo `notifications` os avisos que o fluxo teria gerado (viagem enviada para o admin, aprovada/rejeitada e despesa rejeitada para o colaborador). O serviço `seed` do Compose já chama esse passo; se o Mongo estiver fora do ar ele só avisa.

## Pendências e combinados com o time

1. **Imagens das notas (Renato, S5-10, e Artur, S6-07).** O `object_key` aponta para arquivos que não existem no MinIO/S3, então a URL pré-assinada vai dar 404 na tela de Detalhe. Se a demo precisar mostrar a imagem, dá para subir uma imagem genérica de nota para cada chave.
2. **Mongo/OCR (Pignata, S5-03).** Quando o JSON do OCR passar a ser salvo no Mongo, dá para preencher o `mongo_ref_id` com um documento fictício.
