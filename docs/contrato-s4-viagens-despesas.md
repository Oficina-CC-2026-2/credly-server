# Contrato da API — Viagens & Despesas (Sprint 4)

Contrato combinado entre credly-server e o app mobile (S4-09). Gerado a partir de
`app/presentation/http/trip_schemas.py`: os exemplos aqui são os mesmos do Swagger (`/docs`).

Todas as rotas exigem `Authorization: Bearer <access_token>`. O `tenant_id` e o
`user_id` vêm sempre do token. Valores em BRL trafegam como string com 2 casas
(`"120.00"`) e datas como `AAAA-MM-DD`. Erros têm o corpo `{"detail": "mensagem"}`.

| Rota | História | Sucesso | Erros |
| --- | --- | --- | --- |
| `POST /trips` | S4-02 | 201 Created | 401, 403, 422 |
| `GET /trips?page=1&page_size=20` | S4-02 | 200 OK | 401, 403, 422 |
| `GET /trips/{trip_id}` | S4-02 | 200 OK | 401, 403, 404 |
| `POST /trips/{trip_id}/expenses` | S4-04 | 201 Created | 401, 403, 404, 409, 422 |
| `PATCH /expenses/{expense_id}` | S4-05 | 200 OK | 401, 403, 404, 409, 422, 503 |
| `DELETE /expenses/{expense_id}` | S4-05 | 204 No Content | 401, 403, 404, 409, 503 |
| `PATCH /trips/{trip_id}/close` | S4-06 | 200 OK | 401, 403, 404, 409, 422 |
| `POST /uploads/receipts` | S4-03 | 201 Created | 401, 403, 422 |
| `POST /uploads/receipts/read` | S4-03 | 200 OK | 401, 403, 404 |

## Abrir viagem — `POST /trips` (S4-02)

Cria a viagem com status `aberta`; tenant_id e user_id vêm do token.

Requisição:

```json
{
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

Só o dono, com a viagem aberta. A política é reavaliada; trocar a object_key remove a nota anterior do Object Storage.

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
| 503 | O armazenamento de notas falhou; nada foi alterado e o app pode tentar de novo. | Não foi possível remover a nota agora. Tente novamente. |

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
| 503 | O armazenamento de notas falhou; nada foi alterado e o app pode tentar de novo. | Não foi possível remover a nota agora. Tente novamente. |

## Encerrar viagem — `PATCH /trips/{trip_id}/close` (S4-06)

Muda o status para `encerrada`, grava end_date e salva o resumo consolidado por categoria. Viagem encerrada não aceita novas despesas.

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
  "status": "encerrada",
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
