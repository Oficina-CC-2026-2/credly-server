# Catálogo da API: Swagger / OpenAPI

Este arquivo é gerado a partir do OpenAPI real da aplicação (`create_app().openapi()`). A API expõe **87 operações** (68 rotas). Na dúvida, o `/openapi.json` é a fonte da verdade.

- **Swagger UI:** `http://localhost:8000/docs`
- **ReDoc:** `http://localhost:8000/redoc`
- **OpenAPI (JSON):** `http://localhost:8000/openapi.json`

Com `CREDLY_ENVIRONMENT=production` as três URLs acima ficam desligadas.

## Convenções

- **Autenticação:** `POST /auth/login` devolve `access_token` (TTL padrão 300 s) e `refresh_token` (7 dias). Envie `Authorization: Bearer <access_token>` e renove com `POST /auth/refresh`, que **rotaciona** o par: devolve também um novo `refresh_token` e o enviado deixa de valer. Guarde sempre o par mais recente. **Se a resposta se perder**, repita a chamada com o MESMO refresh token antigo, quantas vezes precisar, dentro de `CREDLY_AUTH_REFRESH_REUSE_GRACE_SECONDS` segundos (padrão 10; 0 = rotação estrita) depois da primeira: a API devolve o mesmo par já emitido, sem criar outro. A tolerância vale só para o refresh token imediatamente anterior e só enquanto o novo não foi usado; depois da janela, ou com um token mais antigo, reapresentar um refresh token já trocado é reuso e derruba a sessão inteira (`401`, é preciso entrar de novo). O painel usa as rotas `/auth/browser/*`, com o refresh token em cookie httpOnly e o cabeçalho `X-CSRF-Token`; a mesma tolerância vale para o cookie.
- **Papéis:** `admin`, `financeiro` e `colaborador` pertencem a uma empresa; `super_admin` não tem empresa e recebe `403` nas rotas de viagens, despesas, uploads e analytics.
- **Tenant:** `tenant_id` e `user_id` vêm sempre do token. Ids de outra empresa respondem `404`, nunca `403`.
- **Valores:** dinheiro como texto com 2 casas (`"120.00"`), só BRL; datas `AAAA-MM-DD`.
- **Erros:** `{"detail": "mensagem"}`; os erros de negócio novos mantêm esse texto e também devolvem o código estável em `code` e no cabeçalho `X-Error-Code`. Validação (`422`) devolve `{detail: [{loc, msg, type}]}` sem eco da entrada.
- **Fluxo de uma viagem:** `aberta` -> `PATCH /trips/{id}/close` -> `aguardando_aprovacao` -> `aprovada` ou `rejeitada`. Não existe endpoint de submissão separado: encerrar já envia para aprovação.
- **Fluxo de comprovante:** `POST /uploads/receipts` -> `PUT` do arquivo na URL devolvida (direto no MinIO) -> `POST /trips/{id}/expenses` com `object_key` -> acompanhar `GET /expenses/{id}/ocr` -> se ficar em `revisar`, `PATCH /expenses/{id}/ocr`.
- **Códigos `401` e `403`:** aparecem em toda rota que exige login ou papel; os demais códigos e os schemas vêm do OpenAPI. Payloads detalhados de viagens e despesas estão em [`contrato-s4-viagens-despesas.md`](contrato-s4-viagens-despesas.md).

---

## 1. Sistema e saúde

| Método | Rota | Acesso | Descrição | Entrada | Respostas |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `GET` | `/` | Pública | Banner de status da API. | - | `200` `StatusResponse` |
| `GET` | `/health` | Pública | Liveness: responde `healthy` sempre que o processo está de pé. | - | `200` `StatusResponse` |
| `GET` | `/health/ready` | Pública | Readiness: confere Postgres, MongoDB, Redis e MinIO; `503` se algum falhar. | - | `200` `ReadinessResponse`, `503` |

---

## 2. Autenticação e sessão (`/auth`)

| Método | Rota | Acesso | Descrição | Entrada | Respostas |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `POST` | `/auth/login` | Pública | Login com e-mail e senha (opcionalmente `tenant_cnpj`). Retorna `access_token` e `refresh_token`. `429` no limite de tentativas. | corpo: `LoginRequest` | `200` `TokenResponse`, `401`, `422`, `429`, `503` |
| `POST` | `/auth/refresh` | Pública | Troca um `refresh_token` válido e não revogado por um novo par (`access_token` e `refresh_token`); o enviado deixa de valer. Resposta perdida: repita com o mesmo refresh token antigo, quantas vezes precisar, dentro de `CREDLY_AUTH_REFRESH_REUSE_GRACE_SECONDS` segundos (padrão 10) e receba o mesmo par; fora da janela (ou com token mais antigo) é reuso: `401` e a sessão inteira é revogada. | corpo: `RefreshRequest` | `200` `AccessTokenResponse`, `401`, `422`, `503` |
| `POST` | `/auth/logout` | Pública | Revoga o `refresh_token` enviado no corpo (denylist no Redis). | corpo: `RefreshRequest` | `204`, `422`, `503` |
| `GET` | `/auth/me` | Qualquer usuário autenticado | Perfil do usuário logado: `id`, `role`, `tenant_id`, `tenant_name`. | - | `200` `MeResponse`, `401`, `404`, `503` |
| `POST` | `/auth/browser/login` | Pública | Mesmo login de `/auth/login` (mesmos bloqueios por IP e por conta), mas o refresh token vai no cookie `credly_refresh` (httpOnly, Secure, SameSite=Strict) e o corpo traz só o `access_token`. O cookie legível `credly_csrf` traz o token exigido nas chamadas seguintes. | corpo: `BrowserLoginRequest` | `200` `BrowserSessionResponse`, `401`, `422`, `429`, `503` |
| `POST` | `/auth/browser/refresh` | Pública (cookie de sessão) | Renova o `access_token` do painel lendo o refresh token do cookie e exigindo `X-CSRF-Token`; rotaciona o cookie. Resposta perdida: repita com o mesmo cookie e o mesmo `X-CSRF-Token`, quantas vezes precisar, dentro de `CREDLY_AUTH_REFRESH_REUSE_GRACE_SECONDS` segundos (padrão 10): vêm o mesmo `access_token` e os mesmos cookies (`credly_refresh` e `credly_csrf`) já emitidos; CSRF errado continua `403` e não consome nada. Fora da janela (ou com cookie mais antigo), reusar um refresh token já trocado derruba a sessão inteira (`401`, cookies apagados). | cabeçalho: `X-CSRF-Token`; cookie: `credly_refresh` | `200` `BrowserSessionResponse`, `401`, `403`, `422`, `503` |
| `DELETE` | `/auth/browser/refresh` | Pública (cookie de sessão) | Encerra a sessão do painel: revoga o refresh token e os access tokens do mesmo login e apaga os cookies. Idempotente; exige `X-CSRF-Token` quando há cookie. | cabeçalho: `X-CSRF-Token`; cookie: `credly_refresh` | `204`, `403`, `422`, `503` |
| `POST` | `/auth/password/forgot` | Pública | Pede a recuperação de senha. Responde `202` sempre que o e-mail tem formato válido, exista a conta ou não; havendo conta ativa, envia o link de uso único (60 minutos). Limitado por IP e e-mail. | corpo: `ForgotPasswordRequest` | `202` `ForgotPasswordResponse`, `422`, `429`, `503` |
| `POST` | `/auth/password/reset` | Pública | Redefine a senha com o token recebido por e-mail. | corpo: `ResetPasswordRequest` | `204`, `400`, `422`, `429`, `503` |

---

## 3. Empresas, convites e onboarding (`/tenants`, `/invites`, `/onboarding`)

| Método | Rota | Acesso | Descrição | Entrada | Respostas |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `POST` | `/tenants` | Super admin | Cria uma empresa (tenant). | corpo: `TenantCreate` | `201` `TenantOut`, `401`, `403`, `422` |
| `GET` | `/tenants` | Super admin | Lista as empresas; filtro opcional `search`. | query: `search` | `200` `[TenantOut]`, `401`, `403`, `422` |
| `GET` | `/tenants/me` | Admin da empresa | Dados cadastrais da própria empresa. | - | `200` `TenantOut`, `401`, `403` |
| `PATCH` | `/tenants/me` | Admin da empresa | Atualiza o nome da própria empresa. | corpo: `TenantPatch` | `200` `TenantOut`, `401`, `403`, `422` |
| `PATCH` | `/tenants/{tenant_id}` | Super admin | Atualiza nome, CNPJ ou plano de qualquer empresa. | corpo: `TenantAdminPatch` | `200` `TenantOut`, `401`, `403`, `422` |
| `PATCH` | `/tenants/{tenant_id}/status` | Super admin | Suspende ou reativa uma empresa. | corpo: `StatusPatch` | `200` `TenantOut`, `401`, `403`, `422` |
| `POST` | `/invites` | Super admin | Convida por e-mail o primeiro Admin de uma empresa. | corpo: `IssueInvitationRequest` | `201` `InvitationResponse`, `401`, `403`, `422` |
| `POST` | `/invites/resend` | Super admin | Reenvia o convite do primeiro Admin. | corpo: `IssueInvitationRequest` | `200` `InvitationResponse`, `401`, `403`, `422` |
| `POST` | `/invites/accept` | Pública | Aceita o convite (`token` + senha) e ativa o usuário. | corpo: `AcceptInvitationRequest` | `200` `AcceptedInvitationResponse`, `404`, `409`, `410`, `422` |
| `GET` | `/invites` | Admin da empresa | Lista os convites da empresa, do mais recente ao mais antigo: `pending`, `accepted` ou `expired`. Convites substituídos por um reenvio não aparecem. | - | `200` `[InvitationItem]`, `403` |
| `POST` | `/invites/{invitation_id}/resend` | Admin da empresa | Revoga o convite (pendente ou expirado) e envia um novo link para o mesmo e-mail, papel e nome. | caminho: `invitation_id` | `202` `InvitationItem`, `403`, `404`, `409`, `422` |
| `GET` | `/onboarding/me` | Admin da empresa | Progresso do assistente de onboarding (`empresa`, `categorias`, `politica`, `usuarios`). | - | `200` `Progress`, `401`, `403` |
| `PATCH` | `/onboarding/me` | Admin da empresa | Salva a etapa e o progresso do assistente. | corpo: `Progress` | `200` `Progress`, `401`, `403`, `422` |
| `DELETE` | `/onboarding/me` | Admin da empresa | Reinicia o onboarding. | - | `204`, `401`, `403` |
| `POST` | `/onboarding/me/complete` | Admin da empresa | Marca o onboarding como concluído. | - | `200` `Progress`, `401`, `403` |

---

## 4. Usuários da empresa (`/users`)

| Método | Rota | Acesso | Descrição | Entrada | Respostas |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `GET` | `/users` | Admin da empresa | Lista os usuários da empresa. | - | `200` `[UserResponse]`, `401`, `403` |
| `POST` | `/users` | Admin da empresa | Convida um usuário por e-mail (`role`: `admin` ou `user`). | corpo: `UserInviteRequest` | `201` `UserInviteResponse`, `401`, `403`, `422` |
| `POST` | `/users/import` | Admin da empresa | Importa colaboradores por CSV (`multipart/form-data`, campo `file`, colunas nome, e-mail, role). Devolve linhas aceitas e rejeitadas com os motivos. | corpo: multipart `file` | `200` `UserImportResponse`, `401`, `403`, `422` |
| `PATCH` | `/users/{user_id}` | Admin da empresa | Edita nome e papel. | corpo: `UserUpdateRequest` | `200` `UserResponse`, `401`, `403`, `422` |
| `DELETE` | `/users/{user_id}/deactivate` | Admin da empresa | Desativa o usuário. | - | `204`, `401`, `403`, `422` |
| `POST` | `/users/{user_id}/anonymize` | Admin da empresa | LGPD (S6-15): anonimiza os dados pessoais de um usuário já desativado. | - | `200` `UserResponse`, `401`, `403`, `404`, `409`, `422` |

### Privacidade do titular (`/privacy`)

| Método | Rota | Acesso | Descrição | Entrada | Respostas |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `GET` | `/privacy/me/export` | Usuário da empresa | LGPD: baixa em JSON todos os dados pessoais do próprio usuário (perfil, convites, viagens, despesas com a referência dos comprovantes, notificações, decisões como aprovador). Registrado na auditoria de privacidade. | - | `200` JSON (`Content-Disposition: attachment`), `401`, `403` |
| `GET` | `/privacy/users/{user_id}/export` | Admin da empresa | LGPD: o mesmo documento, de um usuário do tenant, a pedido dele. `motivo` (query, até 500 caracteres) vai para a auditoria. | query: `motivo` | `200` JSON, `401`, `403`, `404`, `422` |

---

## 5. Categorias (`/categories`)

| Método | Rota | Acesso | Descrição | Entrada | Respostas |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `GET` | `/categories` | Usuário de empresa (admin, financeiro, colaborador) | Lista as categorias de despesa da empresa. | - | `200` `[CategoryOut]`, `401`, `403` |
| `POST` | `/categories` | Admin da empresa | Cria uma categoria. | corpo: `CategoryWrite` | `201` `CategoryOut`, `401`, `403`, `422` |
| `PATCH` | `/categories/{category_id}` | Admin da empresa | Edita nome ou situação (`active`). | corpo: `CategoryPatch` | `200` `CategoryOut`, `401`, `403`, `422` |
| `DELETE` | `/categories/{category_id}` | Admin da empresa | Remove ou desativa a categoria. | - | `204`, `401`, `403`, `422` |

---

## 6. Políticas de reembolso (`/policies`)

| Método | Rota | Acesso | Descrição | Entrada | Respostas |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `GET` | `/policies` | Admin da empresa | Lista as políticas (versões) da empresa. | - | `200` `[PolicyResponse]`, `401`, `403` |
| `POST` | `/policies` | Admin da empresa | Cria uma política. | corpo: `PolicyCreate` | `201` `PolicyResponse`, `401`, `403`, `422` |
| `GET` | `/policies/audit` | Admin da empresa | Trilha de auditoria das políticas (MongoDB). | - | `200` `[object]`, `401`, `403` |
| `GET` | `/policies/effective` | Admin da empresa | Política em vigor na data informada em `expense_date`. | query: `expense_date` | `200` `PolicyResponse`, `401`, `403`, `422` |
| `GET` | `/policies/{policy_id}` | Admin da empresa | Consulta uma política. | - | `200` `PolicyResponse`, `401`, `403`, `422` |
| `PATCH` | `/policies/{policy_id}` | Admin da empresa | Atualiza a política (gera nova versão). | corpo: `PolicyUpdate` | `200` `PolicyResponse`, `401`, `403`, `422` |
| `DELETE` | `/policies/{policy_id}` | Admin da empresa | Remove a política. | - | `204`, `401`, `403`, `422` |
| `GET` | `/policies/{policy_id}/audit` | Admin da empresa | Auditoria de uma política. | - | `200` `[object]`, `401`, `403`, `422` |
| `POST` | `/policies/{policy_id}/rules` | Admin da empresa | Adiciona regra (teto, comprovante obrigatório, categoria não reembolsável). | corpo: `RuleCreate` | `201` `RuleResponse`, `401`, `403`, `422` |
| `GET` | `/policies/{policy_id}/rules` | Admin da empresa | Lista as regras da política. | - | `200` `[RuleResponse]`, `401`, `403`, `422` |
| `GET` | `/policies/{policy_id}/rules/{rule_id}` | Admin da empresa | Consulta uma regra. | - | `200` `RuleResponse`, `401`, `403`, `422` |
| `PATCH` | `/policies/{policy_id}/rules/{rule_id}` | Admin da empresa | Edita uma regra. | corpo: `RuleUpdate` | `200` `RuleResponse`, `401`, `403`, `422` |
| `DELETE` | `/policies/{policy_id}/rules/{rule_id}` | Admin da empresa | Remove uma regra. | - | `204`, `401`, `403`, `422` |
| `POST` | `/policies/{policy_id}/simulate` | Admin da empresa | Simula uma despesa hipotética (`conforme`, `alerta` ou `violacao`) sem gravar nada. | corpo: `SimulationRequest` | `200` `SimulationResponse`, `401`, `403`, `422` |

---

## 7. Upload de comprovantes (`/uploads/receipts`)

| Método | Rota | Acesso | Descrição | Entrada | Respostas |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `POST` | `/uploads/receipts` | Colaborador | Gera a URL pré-assinada de `PUT` e a `object_key` do comprovante (JPEG, PNG ou PDF, até 10 MB). O arquivo vai direto ao MinIO, não pela API. | corpo: `ReceiptUploadRequest` | `201` `ReceiptUploadResponse`, `401`, `403`, `422` |
| `POST` | `/uploads/receipts/confirm` | Colaborador | Confirma o envio: o servidor lê o arquivo, confere o conteúdo (JPEG, PNG ou PDF pelos magic bytes) contra o tipo declarado e, se não bater, apaga o objeto e responde `422`. Se já houver comprovante com a chave, só o dono confirma e o SHA-256 é gravado nele. | corpo: `ReceiptConfirmRequest` | `200` `ReceiptConfirmResponse`, `401`, `403`, `404`, `422`, `503` |
| `POST` | `/uploads/receipts/read` | Colaborador (só as próprias notas), admin e financeiro (as do tenant) | Gera a URL pré-assinada de leitura de um comprovante. `404` para chave de outra empresa, nota de outro colaborador, chave sem comprovante vinculado ou objeto inexistente (sem distinguir o motivo). | corpo: `ReceiptReadRequest` | `200` `ReceiptReadResponse`, `401`, `403`, `404`, `422`, `503` |

---

## 8. Viagens (`/trips`)

| Método | Rota | Acesso | Descrição | Entrada | Respostas |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `POST` | `/trips` | Usuário de empresa (admin, financeiro, colaborador) | Abre uma viagem (`aberta`) com cidade de origem, data de início e `idempotency_key` UUID opcional. A primeira resposta é `201`; repetir a mesma chave e os mesmos dados devolve a mesma viagem com `200` e `Idempotency-Replayed: true`; reutilizá-la com outros dados devolve `409`. | corpo: `TripCreate` | `200`, `201` `TripResponse`, `401`, `403`, `409`, `422` |
| `GET` | `/trips` | Usuário de empresa (admin, financeiro, colaborador) | Lista viagens com paginação: admin e financeiro (somente leitura) veem a empresa toda; o colaborador só as próprias. | query: `page`, `page_size` | `200` `TripListResponse`, `401`, `403`, `422` |
| `GET` | `/trips/{trip_id}` | Usuário de empresa: dono da viagem, admin ou financeiro (somente leitura) | Detalhe da viagem com despesas, totais por categoria e total geral. | - | `200` `TripDetailResponse`, `401`, `403`, `404`, `422` |
| `PATCH` | `/trips/{trip_id}/close` | Usuário de empresa: dono da viagem ou admin | Encerra e envia para aprovação (`aguardando_aprovacao`). `409` enquanto houver despesa em `revisar` ou OCR pendente. | corpo: `TripClose` | `200` `TripCloseResponse`, `401`, `403`, `404`, `409`, `422` |
| `POST` | `/trips/{trip_id}/approve` | Admin da empresa | Aprova a viagem. Proíbe autoaprovação; `409` se não estiver aguardando aprovação. | - | `200` `TripResponse`, `401`, `403`, `422` |
| `POST` | `/trips/{trip_id}/reject` | Admin da empresa | Rejeita a viagem; o motivo (`reason`, até 500 caracteres) é obrigatório. | corpo: `RejectionRequest` | `200` `TripResponse`, `401`, `403`, `422` |
| `POST` | `/trips/{trip_id}/reopen` | Colaborador dono da viagem | Reabre uma viagem `rejeitada` (volta para `aberta`) para corrigir e enviar de novo por `PATCH /trips/{id}/close`. O motivo da rejeição fica na viagem até o novo envio. | - | `200` `TripResponse`, `403`, `404`, `409`, `422`, `503` |

---

## 9. Despesas e OCR (`/trips/{id}/expenses`, `/expenses`)

| Método | Rota | Acesso | Descrição | Entrada | Respostas |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `POST` | `/trips/{trip_id}/expenses` | Usuário de empresa: dono da viagem ou admin | Registra uma despesa e avalia a política. Aceita `issuer_cnpj` e `idempotency_key`; com `object_key`, cria o comprovante (`ocr_status: pendente`) e enfileira o OCR/QR code. Divergência entre o CNPJ informado e o lido gera alerta. | corpo: `ExpenseCreate` | `201` `ExpenseResponse`, `401`, `403`, `404`, `409`, `422` |
| `PATCH` | `/expenses/{expense_id}` | Usuário de empresa: dono da viagem ou admin | Edita a despesa, inclusive `issuer_cnpj`, enquanto a viagem está `aberta`, reavalia a política e sinaliza divergência com o CNPJ lido. | corpo: `ExpenseUpdate` | `200` `ExpenseResponse`, `401`, `403`, `404`, `409`, `422` |
| `DELETE` | `/expenses/{expense_id}` | Usuário de empresa: dono da viagem ou admin | Remove a despesa e o comprovante (viagem `aberta`). | - | `204`, `401`, `403`, `404`, `409`, `422` |
| `GET` | `/expenses/{expense_id}/ocr` | Colaborador (dono) ou admin | Resultado da leitura do comprovante (OCR ou NFC-e na SEFAZ), com confiança por campo. | - | `200` `ExpenseOcrResponse`, `401`, `403`, `404`, `422`, `503` |
| `PATCH` | `/expenses/{expense_id}/ocr` | Colaborador (dono) ou admin | Correção manual de uma despesa em `revisar` (valor, categoria, data); reavalia a política. | corpo: `ExpenseOcrCorrectionInput` | `200` `ExpenseResponse`, `401`, `403`, `404`, `409`, `422` |
| `POST` | `/expenses/{expense_id}/approve` | Admin da empresa | Aprova uma despesa individual. | - | `200` `ExpenseResponse`, `401`, `403`, `422` |
| `POST` | `/expenses/{expense_id}/reject` | Admin da empresa | Rejeita uma despesa individual; o motivo (`reason`) é obrigatório. | corpo: `RejectionRequest` | `200` `ExpenseResponse`, `401`, `403`, `422` |

---

## 10. Fila de aprovação (`/approvals`)

| Método | Rota | Acesso | Descrição | Entrada | Respostas |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `GET` | `/approvals/trips` | Admin da empresa | Fila de viagens `aguardando_aprovacao`, mais antigas primeiro, sem as do próprio aprovador. Filtro `compliant_only`. | query: `page`, `page_size`, `compliant_only` | `200` `PendingTripListResponse`, `401`, `403`, `422` |
| `POST` | `/approvals/trips/approve` | Admin da empresa | Aprova em lote (1 a 50 viagens conformes). Devolve `approved` e `skipped` com o código do motivo; `503` se a auditoria falhar. | corpo: `BatchApprovalRequest` | `200` `BatchApprovalResponse`, `401`, `403`, `422` |

---

## 11. Notificações (`/notifications`)

| Método | Rota | Acesso | Descrição | Entrada | Respostas |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `GET` | `/notifications` | Qualquer usuário com empresa | Notificações do usuário, com `unread_count`; filtro `unread_only`. | query: `unread_only`, `page`, `page_size` | `200` `NotificationListResponse`, `401`, `403`, `422` |
| `POST` | `/notifications/read-all` | Qualquer usuário com empresa | Marca todas como lidas e devolve `updated`. | - | `200` `MarkAllReadResponse`, `401`, `403` |
| `POST` | `/notifications/{notification_id}/read` | Qualquer usuário com empresa | Marca uma como lida (`404` se não for do usuário). | - | `204`, `401`, `403`, `404`, `422` |

---

## 12. Dashboard do gestor e previsões (`/analytics`)

| Método | Rota | Acesso | Descrição | Entrada | Respostas |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `GET` | `/analytics/dashboard` | Admin ou financeiro | Gasto por categoria e mês, aprovações pendentes, tempo médio de aprovação e previsões WMA. Com `from` e `to` (`AAAA-MM`) devolve só os campos do dashboard S6-06. | query: `from`, `to`, `months`, `horizon_months` | `200` `ManagerDashboardResponse`, `401`, `403`, `422` |
| `GET` | `/analytics/forecasts` | Admin ou financeiro | Previsão por categoria (média móvel ponderada); parâmetros `months` e `horizon_months`. | query: `months`, `horizon_months` | `200` `[CategoryForecastSummaryResponse]`, `401`, `403`, `422` |
| `POST` | `/analytics/forecasts/recalculate` | Somente admin (`financeiro` recebe `403`) | Recalcula e grava as previsões da empresa agora. | - | `200` `ManagerDashboardResponse`, `401`, `403`, `422` |

---

## 13. Super admin (`/super-admin`)

| Método | Rota | Acesso | Descrição | Entrada | Respostas |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `GET` | `/super-admin/dashboard` | Super admin | Métricas globais da plataforma: empresas ativas, comprovantes com falha e viagens por mês. | - | `200` `SuperAdminDashboard`, `401`, `403` |

---

## 14. Pagamentos e exportação contábil (`/payments`)

Fluxo: viagem `aprovada` entra na fila (`payment_status=pendente`) -> o financeiro cria um lote (`em_lote`) -> marca o lote como `pago` ou `falhou`. Viagem com pagamento `falhou` volta à fila e pode entrar em um novo lote. O colaborador é notificado ao pagar e ao falhar.

| Método | Rota | Acesso | Descrição | Entrada | Respostas |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `GET` | `/payments/trips` | Financeiro e admin (tenant todo); colaborador só as próprias | Viagens aprovadas com `payment_status`, valor a reembolsar e último lote. É a fila de origem do lote (`payment_status=pendente`). | query: `payment_status`, `page`, `page_size` | `200` `TripPaymentListResponse`, `422` |
| `GET` | `/payments/trips/{trip_id}` | Financeiro e admin; colaborador só a própria (`404` nas demais) | Situação de pagamento de uma viagem; `409` enquanto não estiver aprovada. | caminho: `trip_id` | `200` `TripPaymentResponse`, `404`, `409`, `422` |
| `POST` | `/payments/batches` | Financeiro | Agrupa viagens aprovadas (pagamento `pendente` ou `falhou`) em um lote `em_lote`. `409` se alguma não existe no tenant, não está aprovada, já está em lote ativo ou paga, ou não tem valor a reembolsar; `403` se alguma for do próprio financeiro. | corpo: `BatchCreate` | `201` `BatchResponse`, `403`, `409`, `422`, `503` |
| `GET` | `/payments/batches` | Financeiro e admin (leitura) | Lista os lotes, mais recentes primeiro; filtro opcional por `status`. | query: `page`, `page_size`, `status` | `200` `BatchListResponse`, `422` |
| `GET` | `/payments/batches/{batch_id}` | Financeiro e admin (leitura) | Detalhe de um lote. | caminho: `batch_id` | `200` `BatchResponse`, `404`, `422` |
| `POST` | `/payments/batches/{batch_id}/paid` | Financeiro | Marca o lote como pago (`paid_at` com fuso, não futuro; padrão agora), com referência do pagamento e quem pagou. Todas as viagens passam a `paga`. Um lote só é finalizado uma vez. | corpo: `BatchSettlement` | `200` `BatchResponse`, `403`, `404`, `409`, `422`, `503` |
| `POST` | `/payments/batches/{batch_id}/failed` | Financeiro | Marca o lote como `falhou`, com motivo; as viagens saem do lote ativo e podem entrar em um novo. | corpo: `BatchFailure` | `200` `BatchResponse`, `403`, `404`, `409`, `422`, `503` |
| `GET` | `/payments/accounting-export` | Financeiro e admin | Despesas não rejeitadas de viagens aprovadas com `expense_date` entre `start_date` e `end_date` (inclusive), uma linha por despesa, para o ERP. `format=csv` (padrão pt-BR: `;` e `,` decimal, UTF-8 com BOM) ou `format=json`. | query: `start_date`, `end_date`, `format`, `separator`, `decimal_separator`, `bom`, `payment_status` | `200` (arquivo), `403`, `422` |
