# Contrato da API — Viagens & Despesas (Sprints 4 e 5)

Contrato combinado entre credly-server e o app mobile (S4-09). Gerado a partir de
`app/presentation/http/trip_schemas.py`: os exemplos aqui são os mesmos do Swagger (`/docs`).

Todas as rotas exigem `Authorization: Bearer <access_token>`. O `tenant_id` e o
`user_id` vêm sempre do token. Valores em BRL trafegam como string com 2 casas
(`"120.00"`) e datas como `AAAA-MM-DD`. Erros têm o corpo `{"detail": "mensagem"}`.

| Rota | História | Sucesso | Erros |
| --- | --- | --- | --- |
| `POST /trips` | S4-02 | 201 Created; 200 em repetição idempotente | 401, 403, 409, 422 |
| `GET /trips?page=1&page_size=20` | S4-02 | 200 OK | 401, 403, 422 |
| `GET /trips/{trip_id}` | S4-02 | 200 OK | 401, 403, 404 |
| `POST /trips/{trip_id}/expenses` | S4-04 | 201 Created | 401, 403, 404, 409, 422 |
| `PATCH /expenses/{expense_id}` | S4-05 | 200 OK | 401, 403, 404, 409, 422 |
| `DELETE /expenses/{expense_id}` | S4-05 | 204 No Content | 401, 403, 404, 409 |
| `PATCH /trips/{trip_id}/close` | S4-06 | 200 OK | 401, 403, 404, 409, 422 |
| `POST /trips/{trip_id}/approve` | S5-08 | 200 OK | 401, 403, 404, 409 |
| `POST /trips/{trip_id}/reject` | S5-08 | 200 OK | 401, 403, 404, 409, 422 |
| `POST /expenses/{expense_id}/approve` | S5-08 | 200 OK | 401, 403, 404, 409 |
| `POST /expenses/{expense_id}/reject` | S5-08 | 200 OK | 401, 403, 404, 409, 422 |
| `POST /uploads/receipts` | S4-03 | 201 Created | 401, 403, 422 |
| `POST /uploads/receipts/confirm` | S4-03 | 200 OK | 401, 403, 404, 422, 503 |
| `POST /uploads/receipts/read` | S4-03 | 200 OK | 401, 403, 404, 503 |
| `GET /analytics/dashboard?from=AAAA-MM&to=AAAA-MM` | S6-06 | 200 OK | 401, 403, 422 |

## Abrir viagem — `POST /trips` (S4-02)

Cria a viagem com status `aberta`; tenant_id e user_id vêm do token. O
`idempotency_key` é opcional e deve ser um UUID gerado uma vez pelo app: a mesma
chave com os mesmos dados devolve a viagem original com `200 OK` e
`Idempotency-Replayed: true`; com dados diferentes, devolve `409`.

Requisição:

```json
{
  "idempotency_key": "7c9e6679-7425-40de-944b-e07fc1f90ae7",
  "origin_city": "Brasília",
  "start_date": "2026-10-20"
}
```

Resposta `201 Created`:

```json
{
  "id": "6f1c2a8e-3b4d-4c5e-9f60-7a8b9c0d1e2f",
  "tenant_id": "bc715849-43e7-4ffd-9a02-f1d886be6567",
  "user_id": "00000000-0000-0000-0000-000000000201",
  "origin_city": "Brasília",
  "start_date": "2026-10-20",
  "end_date": null,
  "status": "aberta",
  "created_at": "2026-10-20T09:12:00-03:00"
}
```

| Código | Quando | Exemplo de `detail` |
| --- | --- | --- |
| 401 | Token ausente, inválido ou expirado. | Não autenticado |
| 403 | Tenant suspenso ou usuário sem tenant (Super Admin). | Tenant suspenso |
| 422 | Corpo ou parâmetros inválidos (formato, valor ≤ 0, mais de 2 casas, data antes do início da viagem, campo desconhecido). | lista de erros de validação |

## Listar viagens — `GET /trips?page=1&page_size=20` (S4-02)

Paginação por `page` (≥ 1) e `page_size` (1–100, padrão 20). Colaborador vê só as próprias viagens; Admin vê as do tenant.

Resposta `200 OK`:

```json
{
  "items": [
    {
      "id": "6f1c2a8e-3b4d-4c5e-9f60-7a8b9c0d1e2f",
      "tenant_id": "bc715849-43e7-4ffd-9a02-f1d886be6567",
      "user_id": "00000000-0000-0000-0000-000000000201",
      "origin_city": "Brasília",
      "start_date": "2026-10-20",
      "end_date": null,
      "status": "aberta",
      "created_at": "2026-10-20T09:12:00-03:00"
    }
  ],
  "page": 1,
  "page_size": 20,
  "total": 1
}
```

| Código | Quando | Exemplo de `detail` |
| --- | --- | --- |
| 401 | Token ausente, inválido ou expirado. | Não autenticado |
| 403 | Tenant suspenso ou usuário sem tenant (Super Admin). | Tenant suspenso |
| 422 | Corpo ou parâmetros inválidos (formato, valor ≤ 0, mais de 2 casas, data antes do início da viagem, campo desconhecido). | lista de erros de validação |

## Consultar viagem — `GET /trips/{trip_id}` (S4-02)

Traz as despesas e o total parcial por categoria.

Resposta `200 OK`:

```json
{
  "id": "6f1c2a8e-3b4d-4c5e-9f60-7a8b9c0d1e2f",
  "tenant_id": "bc715849-43e7-4ffd-9a02-f1d886be6567",
  "user_id": "00000000-0000-0000-0000-000000000201",
  "origin_city": "Brasília",
  "start_date": "2026-10-20",
  "end_date": null,
  "status": "aberta",
  "created_at": "2026-10-20T09:12:00-03:00",
  "expenses": [
    {
      "id": "9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d",
      "trip_id": "6f1c2a8e-3b4d-4c5e-9f60-7a8b9c0d1e2f",
      "category_id": "30000000-0000-0000-0000-000000000001",
      "amount": "120.00",
      "expense_date": "2026-10-21",
      "status": "registrada",
      "policy_status": "alerta",
      "policy_reasons": [
        "Alimentação: R$ 120,00 acima do limite de R$ 80,00"
      ],
      "ocr_status": "pendente",
      "receipt": {
        "id": "5e4d3c2b-1a0f-4e9d-8c7b-6a5f4e3d2c1b",
        "object_key": "bc715849-43e7-4ffd-9a02-f1d886be6567/receipts/4d3c2b1a-0f9e-4d8c-b7a6-5e4d3c2b1a0f.jpg",
        "ocr_status": "pendente"
      }
    }
  ],
  "totals_by_category": [
    {
      "category_id": "30000000-0000-0000-0000-000000000001",
      "category_name": "Alimentação",
      "total": "120.00",
      "expense_count": 1
    }
  ],
  "total": "120.00"
}
```

| Código | Quando | Exemplo de `detail` |
| --- | --- | --- |
| 401 | Token ausente, inválido ou expirado. | Não autenticado |
| 403 | Tenant suspenso ou usuário sem tenant (Super Admin). | Tenant suspenso |
| 404 | Viagem não existe, é de outro tenant ou de outro colaborador. | Viagem não encontrada |

## Registrar despesa — `POST /trips/{trip_id}/expenses` (S4-04)

Avalia a despesa na política vigente (S3-12) e devolve o resultado; com object_key, cria a nota com ocr_status `pendente`.

Requisição:

```json
{
  "category_id": "30000000-0000-0000-0000-000000000001",
  "amount": "120.00",
  "expense_date": "2026-10-21",
  "object_key": "bc715849-43e7-4ffd-9a02-f1d886be6567/receipts/4d3c2b1a-0f9e-4d8c-b7a6-5e4d3c2b1a0f.jpg",
  "has_receipt": true
}
```

Resposta `201 Created`:

```json
{
  "id": "9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d",
  "trip_id": "6f1c2a8e-3b4d-4c5e-9f60-7a8b9c0d1e2f",
  "category_id": "30000000-0000-0000-0000-000000000001",
  "amount": "120.00",
  "expense_date": "2026-10-21",
  "status": "registrada",
  "policy_status": "alerta",
  "policy_reasons": [
    "Alimentação: R$ 120,00 acima do limite de R$ 80,00"
  ],
  "ocr_status": "pendente",
  "receipt": {
    "id": "5e4d3c2b-1a0f-4e9d-8c7b-6a5f4e3d2c1b",
    "object_key": "bc715849-43e7-4ffd-9a02-f1d886be6567/receipts/4d3c2b1a-0f9e-4d8c-b7a6-5e4d3c2b1a0f.jpg",
    "ocr_status": "pendente"
  }
}
```

| Código | Quando | Exemplo de `detail` |
| --- | --- | --- |
| 401 | Token ausente, inválido ou expirado. | Não autenticado |
| 403 | Tenant suspenso ou usuário sem tenant (Super Admin). | Tenant suspenso |
| 404 | Viagem não existe, é de outro tenant ou de outro colaborador. | Viagem não encontrada |
| 409 | A viagem está encerrada e não aceita alterações. | Viagem encerrada |
| 422 | Corpo ou parâmetros inválidos (formato, valor ≤ 0, mais de 2 casas, data antes do início da viagem, campo desconhecido). | lista de erros de validação |

## Editar despesa — `PATCH /expenses/{expense_id}` (S4-05)

Só o dono, com a viagem aberta. A política é reavaliada.

Requisição:

```json
{
  "amount": "75.50"
}
```

Resposta `200 OK`:

```json
{
  "id": "9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d",
  "trip_id": "6f1c2a8e-3b4d-4c5e-9f60-7a8b9c0d1e2f",
  "category_id": "30000000-0000-0000-0000-000000000001",
  "amount": "120.00",
  "expense_date": "2026-10-21",
  "status": "registrada",
  "policy_status": "alerta",
  "policy_reasons": [
    "Alimentação: R$ 120,00 acima do limite de R$ 80,00"
  ],
  "ocr_status": "pendente",
  "receipt": {
    "id": "5e4d3c2b-1a0f-4e9d-8c7b-6a5f4e3d2c1b",
    "object_key": "bc715849-43e7-4ffd-9a02-f1d886be6567/receipts/4d3c2b1a-0f9e-4d8c-b7a6-5e4d3c2b1a0f.jpg",
    "ocr_status": "pendente"
  }
}
```

| Código | Quando | Exemplo de `detail` |
| --- | --- | --- |
| 401 | Token ausente, inválido ou expirado. | Não autenticado |
| 403 | Tenant suspenso ou usuário sem tenant (Super Admin). | Tenant suspenso |
| 404 | Despesa não existe, é de outro tenant ou de outro colaborador. | Despesa não encontrada |
| 409 | A viagem está encerrada e não aceita alterações. | Viagem encerrada |
| 422 | Corpo ou parâmetros inválidos (formato, valor ≤ 0, mais de 2 casas, data antes do início da viagem, campo desconhecido). | lista de erros de validação |

## Excluir despesa — `DELETE /expenses/{expense_id}` (S4-05)

Só o dono, com a viagem aberta. Remove também a nota do Object Storage.

Resposta `204 No Content`:

Sem corpo.

| Código | Quando | Exemplo de `detail` |
| --- | --- | --- |
| 401 | Token ausente, inválido ou expirado. | Não autenticado |
| 403 | Tenant suspenso ou usuário sem tenant (Super Admin). | Tenant suspenso |
| 404 | Despesa não existe, é de outro tenant ou de outro colaborador. | Despesa não encontrada |
| 409 | A viagem está encerrada e não aceita alterações. | Viagem encerrada |

## Encerrar viagem — `PATCH /trips/{trip_id}/close` (S4-06)

Envia a viagem encerrada para `aguardando_aprovacao`, grava end_date e salva o resumo consolidado por categoria. Despesas em `revisar` ou com a nota ainda no OCR (`receipt.ocr_status` `pendente` ou `processando`) impedem o envio, e a viagem deixa de aceitar alterações.

Requisição:

```json
{
  "end_date": "2026-10-24"
}
```

Resposta `200 OK`:

```json
{
  "id": "6f1c2a8e-3b4d-4c5e-9f60-7a8b9c0d1e2f",
  "tenant_id": "bc715849-43e7-4ffd-9a02-f1d886be6567",
  "user_id": "00000000-0000-0000-0000-000000000201",
  "origin_city": "Brasília",
  "start_date": "2026-10-20",
  "end_date": "2026-10-24",
  "status": "aguardando_aprovacao",
  "created_at": "2026-10-20T09:12:00-03:00",
  "summary": {
    "total": "1450.00",
    "expense_count": 5,
    "totals_by_category": [
      {
        "category_id": "30000000-0000-0000-0000-000000000002",
        "category_name": "Hospedagem",
        "total": "1250.00",
        "expense_count": 3
      },
      {
        "category_id": "30000000-0000-0000-0000-000000000001",
        "category_name": "Alimentação",
        "total": "200.00",
        "expense_count": 2
      }
    ],
    "closed_at": "2026-10-24T18:40:00-03:00"
  }
}
```

| Código | Quando | Exemplo de `detail` |
| --- | --- | --- |
| 401 | Token ausente, inválido ou expirado. | Não autenticado |
| 403 | Tenant suspenso ou usuário sem tenant (Super Admin). | Tenant suspenso |
| 404 | Viagem não existe, é de outro tenant ou de outro colaborador. | Viagem não encontrada |
| 409 | A viagem está encerrada e não aceita alterações. | Viagem encerrada |
| 422 | Corpo ou parâmetros inválidos (formato, valor ≤ 0, mais de 2 casas, data antes do início da viagem, campo desconhecido). | lista de erros de validação |

## Fila de aprovação (S5-07)

`GET /approvals/trips?page=1&page_size=20`, apenas `admin`. Lista as viagens do tenant do token em `aguardando_aprovacao`, mais antigas primeiro, sem as viagens do próprio aprovador. A resposta segue o formato paginado de `GET /trips`.

## Aprovação em lote (S5-14)

`POST /approvals/trips/approve`, apenas `admin`. Corpo: `{"trip_ids": [uuid, ...]}`, com 1 a 50 ids. Ids repetidos são ignorados e campos extras são rejeitados com `422`.

Resposta `200`: `{"batch_id": uuid, "approved": [TripResponse], "skipped": [{"trip_id", "code", "reason"}]}`. `skipped` segue a ordem do pedido. Códigos:

| `code` | Quando |
| --- | --- |
| `nao_encontrada` | Viagem inexistente ou de outro tenant |
| `propria_viagem` | Viagem do próprio aprovador |
| `fora_da_fila` | Viagem que não está em `aguardando_aprovacao` |
| `nao_conforme` | Alguma despesa com alerta, violação ou sem avaliação de política, rejeitada, em revisão ou com OCR pendente |

Se a auditoria falhar, nenhuma viagem é aprovada e a resposta é `503`. A fila `GET /approvals/trips` informa, em cada item, `compliant`, `noncompliance_reason`, `expense_count` e `total`, e aceita `compliant_only=true`.

## Aprovar ou rejeitar viagem e despesa (S5-08)

Somente um usuário `admin` do mesmo tenant pode decidir. O gestor não pode decidir a própria viagem nem suas despesas. A viagem precisa estar em `aguardando_aprovacao`; uma decisão repetida responde `409 Conflict`.

Para aprovar, envie `POST` sem corpo para `/trips/{trip_id}/approve` ou `/expenses/{expense_id}/approve`. Para rejeitar, use a rota equivalente terminada em `/reject` com motivo obrigatório:

```json
{
  "reason": "Despesa sem comprovante válido"
}
```

A resposta contém o recurso com status `aprovada` ou `rejeitada`. Cada decisão grava no MongoDB o gestor, o instante, o tenant, o recurso, o motivo e os estados anterior e posterior. Se a gravação da auditoria falhar, a decisão é desfeita e a resposta é `503`.

| Código | Quando |
| --- | --- |
| 401 | Token ausente, inválido ou expirado. |
| 403 | Papel diferente de `admin` ou tentativa de decidir a própria viagem. |
| 404 | Recurso inexistente ou pertencente a outro tenant. |
| 409 | Viagem fora de `aguardando_aprovacao` ou recurso já decidido. |
| 422 | Motivo de rejeição ausente, vazio ou maior que 500 caracteres, ou campo extra no corpo. |
| 503 | Trilha de auditoria indisponível; nada foi alterado. |

## Notificações in-app (S5-12) e por e-mail (S5-15)

Qualquer usuário com tenant lê apenas as próprias notificações. O tenant e o usuário vêm do token.

| Método | Rota | Resultado |
| --- | --- | --- |
| GET | `/notifications?unread_only=false&page=1&page_size=20` | `{items, page, page_size, total, unread_count}`, mais recentes primeiro |
| POST | `/notifications/{id}/read` | `204`; `404` se a notificação não for do usuário |
| POST | `/notifications/read-all` | `{"updated": n}` |

Cada item tem `id`, `kind` (`viagem_enviada`, `viagem_aprovada`, `viagem_rejeitada`, `despesa_aprovada`, `despesa_rejeitada`), `title`, `body`, `data`, `read` e `created_at`. Nas notificações de viagem, `data.totals_by_category` traz `category_name`, `total` e `expense_count`, e `data.reason` traz o motivo da rejeição.

O e-mail é enviado no envio da viagem (para os admins) e na decisão da viagem (para o dono). Decisões de despesa geram apenas a notificação in-app.

## Dashboard do Gestor — `GET /analytics/dashboard` (S6-06)

Indicadores do tenant do token (RLS), para `admin` e `financeiro`; os demais perfis
e o Super Admin (sem tenant) recebem `403`. Um `tenant_id` na query é ignorado.

**Período.** `from` e `to` no formato `AAAA-MM`, meses fechados. Sem parâmetros, os
últimos 6 meses até o mês atual. `422` quando o mês é inválido, `from` é posterior a
`to` ou o intervalo passa de 24 meses.

**O que entra nos gastos.** Despesas com `expense_date` no período, **exceto** despesas
rejeitadas e qualquer despesa de viagem rejeitada. Não há moeda no modelo de despesa:
todos os valores são BRL (`currency: "BRL"`), sem conversão. O mês do gasto é o de
`expense_date` (data, sem fuso).

**Aguardando aprovação.** Fotografia atual da fila (`aguardando_aprovacao`), independente
do período: quantidade, soma dos gastos dessas viagens e as 5 mais antigas pelo envio.
`waiting_seconds` e `submitted_at` vêm `null` em viagens enviadas antes da S6-06.

**Tempo médio.** Do envio (`trip.submitted_at`, gravado na S5-07) à decisão
(`trip.decided_at`, gravado na S5-08, individual ou em lote), contando aprovações e
rejeições decididas no período. O mês da decisão é calculado em `America/Sao_Paulo`
(uma decisão às 01h UTC de 1/12 conta em novembro). Viagens decididas antes da S6-06
não têm esses instantes e ficam fora da média; não há backfill a partir da auditoria
do Mongo.

```json
{
  "period": {"start": "2026-06", "end": "2026-11", "timezone": "America/Sao_Paulo"},
  "currency": "BRL",
  "amount": "160.00",
  "expense_count": 4,
  "by_category": [
    {"category_id": "…", "category_name": "Alimentação", "amount": "140.00", "expense_count": 3}
  ],
  "by_month": [{"month": "2026-06", "amount": "0.00", "expense_count": 0}],
  "pending_approval": {
    "count": 3,
    "amount": "50.00",
    "oldest": [{
      "trip_id": "…", "user_id": "…", "user_name": "Colaboradora", "origin_city": "Brasília",
      "end_date": "2026-09-03", "submitted_at": "2026-11-01T10:00:00Z",
      "waiting_seconds": 1382400, "amount": "30.00"
    }]
  },
  "approval_time": {
    "average_seconds": 42000,
    "decided_trips": 3,
    "by_month": [{"month": "2026-10", "average_seconds": 54000, "decided_trips": 2}]
  }
}
```

`by_month` (gastos e tempo médio) traz todos os meses do período, inclusive os vazios
(`"0.00"` e `average_seconds: null`). `by_category` vem em ordem decrescente de valor.

## Envio da nota — `POST /uploads/receipts` (S4-03)

1. O app pede a URL com `{"content_type": "image/jpeg", "size_bytes": 2457600}`.
2. Envia o arquivo com `PUT` na `upload_url`, usando os `required_headers`, em até 5 minutos.
3. Manda a `object_key` recebida em `POST /trips/{trip_id}/expenses`.

Aceita JPEG, PNG e PDF até 10 MB. A chave sempre começa com `{tenant_id}/receipts/`.

## Pontos em aberto

- Onde salvar o resumo consolidado da S4-06 (tabela `trip_summary` ou campo na viagem): combinar com o Lucas.
- Totais por categoria seguem a "seção 9 do documento" citada na S4-06; conferir quando o documento estiver disponível.
- Admin pode abrir viagem? O contrato permite a qualquer usuário com tenant; confirmar com o PO.
- App mobile (credly-web, `trip-service.ts`): ler `items` da listagem paginada em vez de uma lista simples.
