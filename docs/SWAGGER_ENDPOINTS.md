# Catálogo Completo da API — Swagger / OpenAPI

A documentação interativa oficial do Swagger UI está disponível em:
- **Swagger UI:** `http://localhost:8000/docs`
- **ReDoc:** `http://localhost:8000/redoc`
- **OpenAPI Schema (JSON):** `http://localhost:8000/openapi.json`

Abaixo está o inventário de referência de todos os 72 endpoints organizados por módulo de serviço.

---

## 1. Autenticação e Sessão (`/auth`)

| Método | Rota | Autenticação / Papel | Descrição | Respostas |
| :--- | :--- | :--- | :--- | :--- |
| `POST` | `/auth/login` | Pública | Login com e-mail corporativo e senha (Argon2id). Retorna `access_token` e `refresh_token`. | `200`, `401`, `422`, `429` |
| `POST` | `/auth/refresh` | Pública (`Bearer refresh_token`) | Renova o access token a partir de um refresh token válido e não revogado. | `200`, `401`, `422` |
| `POST` | `/auth/logout` | Autenticada | Invalida o token atual e adiciona à denylist do Redis. | `200`, `401` |
| `GET` | `/auth/me` | Autenticada | Retorna os dados do perfil ativo, papel (`role`), `tenant_id` e permissões. | `200`, `401` |

---

## 2. Viagens Corporativas (`/trips`)

| Método | Rota | Autenticação / Papel | Descrição | Respostas |
| :--- | :--- | :--- | :--- | :--- |
| `GET` | `/trips` | Autenticada | Lista viagens com paginação (`page`, `page_size`, `status`). Respeita o tenant do usuário. | `200`, `401`, `403` |
| `POST` | `/trips` | Colaborador / Admin | Cria uma nova viagem com cidade de origem e data de início. | `201`, `400`, `401`, `422` |
| `GET` | `/trips/{trip_id}` | Autenticada | Retorna detalhes completos da viagem, despesas, comprovantes e status. | `200`, `401`, `404` |
| `PATCH` | `/trips/{trip_id}` | Colaborador / Admin | Atualiza dados básicos de uma viagem aberta (cidade, datas). | `200`, `400`, `401`, `404` |
| `POST` | `/trips/{trip_id}/close` | Colaborador / Admin | Encerra a viagem (modo leitura) e bloqueia novas despesas. | `200`, `400`, `401`, `404` |
| `POST` | `/trips/{trip_id}/submit-approval`| Colaborador | Submete a viagem encerrada para a fila de aprovação do gestor (S5-07). | `200`, `400`, `401`, `409` |

---

## 3. Despesas e Comprovantes (`/expenses` e `/uploads`)

| Método | Rota | Autenticação / Papel | Descrição | Respostas |
| :--- | :--- | :--- | :--- | :--- |
| `GET` | `/expenses` | Autenticada | Lista despesas filtrando por viagem ou período. | `200`, `401` |
| `POST` | `/expenses` | Colaborador / Admin | Registra uma nova despesa vinculada a uma viagem aberta e avalia as regras da política. | `201`, `400`, `401`, `422` |
| `GET` | `/expenses/{expense_id}`| Autenticada | Consulta detalhe de uma despesa específica. | `200`, `401`, `404` |
| `PUT` | `/expenses/{expense_id}`| Colaborador / Admin | Edita valor, categoria ou data de uma despesa em viagem aberta. | `200`, `400`, `401`, `404` |
| `DELETE`| `/expenses/{expense_id}`| Colaborador / Admin | Remove a despesa e o comprovante vinculado no storage S3. | `204`, `401`, `403`, `404` |
| `POST` | `/uploads/receipts/presigned-url` | Colaborador / Admin | Gera uma URL pré-assinada S3/MinIO para upload seguro direto de nota fiscal. | `200`, `400`, `401` |
| `POST` | `/uploads/receipts/read` | Autenticada | Gera URL temporária privada para visualização segura da imagem da nota. | `200`, `401`, `404` |

---

## 4. Aprovação e Gestão de Contas (`/trips` e `/expenses`)

| Método | Rota | Autenticação / Papel | Descrição | Respostas |
| :--- | :--- | :--- | :--- | :--- |
| `POST` | `/trips/{trip_id}/approve` | Admin / Financeiro | Aprova a viagem completa. Proíbe autoaprovação e registra trilha de auditoria. | `200`, `401`, `403`, `404`, `409` |
| `POST` | `/trips/{trip_id}/reject` | Admin / Financeiro | Rejeita a viagem exigindo payload com `{ "reason": "..." }`. | `200`, `400`, `401`, `403`, `404` |
| `POST` | `/trips/bulk-approve` | Admin / Financeiro | Aprovação em lote de múltiplas viagens conformes de uma só vez (S5-14). | `200`, `400`, `401`, `403` |
| `POST` | `/expenses/{expense_id}/approve` | Admin / Financeiro | Aprovação individual de item de despesa. | `200`, `401`, `403`, `404` |
| `POST` | `/expenses/{expense_id}/reject` | Admin / Financeiro | Rejeição individual de despesa informando motivo. | `200`, `400`, `401`, `403`, `404` |

---

## 5. OCR e Correção Manual (`/expenses` e `/ocr`)

| Método | Rota | Autenticação / Papel | Descrição | Respostas |
| :--- | :--- | :--- | :--- | :--- |
| `GET` | `/expenses/{expense_id}/ocr` | Autenticada | Consulta o resultado da leitura OCR (texto, campos extraídos, confiança, status). | `200`, `401`, `404` |
| `PATCH`| `/expenses/{expense_id}/ocr` | Colaborador / Admin | **Correção manual (S5-04):** ajusta valor, data ou categoria de nota com selo Revisar e reavalia a política (S5-06). | `200`, `400`, `401`, `403`, `404` |
| `POST` | `/expenses/nfce/qrcode` | Colaborador | Consulta dados de NFC-e na SEFAZ via leitura de URL do QR Code (S5-11). | `200`, `400`, `401` |

---

## 6. Dashboard do Gestor e Módulo Preditivo (`/analytics`)

| Método | Rota | Autenticação / Papel | Descrição | Respostas |
| :--- | :--- | :--- | :--- | :--- |
| `GET` | `/analytics/dashboard` | Admin / Financeiro | **Dashboard S6-06/S6-13:** retorna gastos por categoria, histórico mensal, tempo médio de aprovação e projeções WMA. Aceita parâmetros opcionais `?from=AAAA-MM&to=AAAA-MM`. | `200`, `401`, `403`, `422` |
| `POST` | `/analytics/forecasts/recalculate` | Admin / Financeiro | Recalcula sob demanda a previsão estatística de despesas futuras para os próximos meses. | `200`, `401`, `403`, `422` |

---

## 7. Políticas Corporativas e Categorias (`/policies` e `/categories`)

| Método | Rota | Autenticação / Papel | Descrição | Respostas |
| :--- | :--- | :--- | :--- | :--- |
| `GET` | `/policies` | Autenticada | Lista versões das políticas de reembolso do tenant. | `200`, `401` |
| `POST` | `/policies` | Admin | Cria uma nova política corporativa. | `201`, `400`, `401`, `403` |
| `POST` | `/policies/{id}/rules` | Admin | Adiciona regra à política (teto por despesa, diária, comprovante obrigatório). Versiona automaticamente. | `201`, `400`, `401`, `403` |
| `PUT` | `/policies/{id}/rules/{rule_id}`| Admin | Edita regra existente da política ativa. | `200`, `400`, `401`, `403` |
| `DELETE`| `/policies/{id}/rules/{rule_id}`| Admin | Remove regra da política com preservação do histórico de versões. | `204`, `401`, `403` |
| `POST` | `/policies/simulate` | Autenticada | Simula uma despesa hipotética e avalia se seria Conforme, Alerta ou Violação sem persistir no banco. | `200`, `400`, `401` |
| `GET` | `/categories` | Autenticada | Lista categorias de despesas ativas da empresa. | `200`, `401` |
| `POST` | `/categories` | Admin | Cadastra nova categoria de despesa para o tenant. | `201`, `400`, `401`, `403` |

---

## 8. Onboarding, Empresa e Usuários (`/onboarding`, `/tenants`, `/users`)

| Método | Rota | Autenticação / Papel | Descrição | Respostas |
| :--- | :--- | :--- | :--- | :--- |
| `GET` | `/onboarding/me` | Admin | Consulta o estado e progresso das etapas de onboarding do tenant. | `200`, `401`, `403` |
| `POST` | `/onboarding/step` | Admin | Salva o progresso e dados de uma etapa do assistente de onboarding. | `200`, `400`, `401`, `403` |
| `GET` | `/tenants/me` | Autenticada | Consulta informações cadastrais da empresa do usuário logado. | `200`, `401` |
| `PUT` | `/tenants/me` | Admin | Atualiza razão social, CNPJ ou configurações da empresa. | `200`, `400`, `401`, `403` |
| `GET` | `/users` | Admin / Financeiro | Lista usuários e colaboradores da empresa atual. | `200`, `401`, `403` |
| `POST` | `/users` | Admin | Cadastra colaborador ou gestor diretamente na empresa. | `201`, `400`, `401`, `403` |
| `POST` | `/users/{id}/anonymize` | Admin | **Anonimização LGPD (S6-15):** desvincula e anonimiza dados pessoais de colaborador desligado. | `200`, `401`, `403`, `404` |
| `POST` | `/invites` | Admin | Envia convite por e-mail para novo usuário ingressar no tenant. | `201`, `400`, `401`, `403` |

---

## 9. Super Admin (`/super-admin`)

| Método | Rota | Autenticação / Papel | Descrição | Respostas |
| :--- | :--- | :--- | :--- | :--- |
| `GET` | `/super-admin/dashboard` | Super Admin | **Dashboard Global (S6-16):** métricas agregadas de todos os tenants, empresas ativas e contagem de notas com erro. | `200`, `401`, `403` |
| `GET` | `/super-admin/tenants` | Super Admin | Lista todas as empresas cadastradas na plataforma. | `200`, `401`, `403` |
| `PATCH`| `/super-admin/tenants/{id}/status`| Super Admin | Suspende temporariamente ou reativa um tenant na plataforma. | `200`, `400`, `401`, `403` |

---

## 10. Sistema e Monitoramento de Saúde (`/health`)

| Método | Rota | Autenticação / Papel | Descrição | Respostas |
| :--- | :--- | :--- | :--- | :--- |
| `GET` | `/health` | Pública | Liveness probe: responde `{"status": "healthy"}` se o processo está em execução. | `200` |
| `GET` | `/health/ready` | Pública | Readiness probe: testa conectividade com PostgreSQL, MongoDB, Redis e MinIO. | `200` (ready), `503` (erro em dependência) |
