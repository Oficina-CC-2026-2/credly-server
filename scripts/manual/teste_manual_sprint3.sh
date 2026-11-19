#!/usr/bin/env bash
set -euo pipefail
BASE_URL=${BASE_URL:-http://localhost:8000}
TMP_DIR=$(mktemp -d)
SUSPENDED=0
cleanup() {
  if [ "$SUSPENDED" = 1 ] && [ -n "${SUPER:-}" ]; then
    curl -sS -X PATCH "$BASE_URL/tenants/bc715849-43e7-4ffd-9a02-f1d886be6567/status" -H "Authorization: Bearer $SUPER" -H 'Content-Type: application/json' -d '{"status":"active"}' >/dev/null || true
  fi
  rm -rf "$TMP_DIR"
}
trap cleanup EXIT

json_field() { python -c "import json,sys; print(json.load(sys.stdin)$1)"; }
request() {
  local method=$1 path=$2 token=${3:-} data=${4:-}
  local args=(-sS --fail-with-body -X "$method" "$BASE_URL$path")
  [ -n "$token" ] && args+=(-H "Authorization: Bearer $token")
  [ -n "$data" ] && args+=(-H 'Content-Type: application/json' -d "$data")
  curl "${args[@]}"
}
login() {
  request POST /auth/login '' "$1" | json_field '["access_token"]'
}
heading() { printf '\n=== %s ===\n' "$1"; }

ADMIN_A=$(login '{"email":"admin@empresaa.com","password":"123456","tenant_cnpj":"11111111111111"}')
ADMIN_B=$(login '{"email":"admin@empresab.com","password":"123456","tenant_cnpj":"22222222222222"}')
SUPER=$(login '{"email":"admin@credly.com","password":"123456"}')
TENANT_A='bc715849-43e7-4ffd-9a02-f1d886be6567'

heading 'S3-03: consultar e editar a própria empresa'
request GET /tenants/me "$ADMIN_A" | tee "$TMP_DIR/tenant-a.json" | python -m json.tool
ORIGINAL_NAME=$(cat "$TMP_DIR/tenant-a.json" | json_field '["name"]')
request PATCH /tenants/me "$ADMIN_A" '{"name":"Empresa A - Teste Manual"}' | python -m json.tool
printf 'Tentativa de alterar CNPJ deve retornar 422:\n'
curl -sS -o "$TMP_DIR/error.json" -w 'HTTP %{http_code}\n' -X PATCH "$BASE_URL/tenants/me" -H "Authorization: Bearer $ADMIN_A" -H 'Content-Type: application/json' -d '{"cnpj":"99999999999999"}'
cat "$TMP_DIR/error.json" | python -m json.tool
request PATCH /tenants/me "$ADMIN_A" "{\"name\":\"$ORIGINAL_NAME\"}" >/dev/null
printf 'Isolamento: Admin B deve enxergar apenas Empresa B:\n'
request GET /tenants/me "$ADMIN_B" | python -m json.tool

heading 'S3-08: categorias reais da API'
request GET /categories "$ADMIN_A" | tee "$TMP_DIR/categories.json" | python -m json.tool
CATEGORY_ID=$(request POST /categories "$ADMIN_A" '{"name":"Categoria Teste Manual"}' | tee "$TMP_DIR/category.json" | json_field '["id"]')
request PATCH "/categories/$CATEGORY_ID" "$ADMIN_A" '{"name":"Categoria Teste Atualizada","active":false}' | python -m json.tool
request DELETE "/categories/$CATEGORY_ID" "$ADMIN_A" >/dev/null
printf 'Categoria criada, atualizada e removida.\n'

heading 'S3-08: progresso do onboarding na API'
request GET /onboarding/me "$ADMIN_A" | python -m json.tool
request PATCH /onboarding/me "$ADMIN_A" '{"currentStep":"categorias","currentStepIndex":1,"completedSteps":["empresa"],"status":"in_progress","persistence":"api"}' | python -m json.tool
printf 'Progresso lido novamente:\n'
request GET /onboarding/me "$ADMIN_A" | python -m json.tool
printf 'Conclusão:\n'
request POST /onboarding/me/complete "$ADMIN_A" | python -m json.tool
request DELETE /onboarding/me "$ADMIN_A" >/dev/null
printf 'Progresso reiniciado.\n'

heading 'S3-08: convite usando POST /users'
EMAIL="manual.$(date +%s)@example.com"
request POST /users "$ADMIN_A" "{\"email\":\"$EMAIL\",\"role\":\"colaborador\"}" | python -m json.tool

heading 'S3-15: simular política sem gravar despesa'
POLICIES=$(request GET /policies "$ADMIN_A")
printf '%s' "$POLICIES" > "$TMP_DIR/policies.json"
POLICY_ID=$(printf '%s' "$POLICIES" | python -c 'import json,sys; p=json.load(sys.stdin); print(next(x["id"] for x in p if x["ativa"]))')
CATEGORY_FOR_SIM=$(request GET "/policies/$POLICY_ID/rules" "$ADMIN_A" | python -c 'import json,sys; print(json.load(sys.stdin)[0]["category_id"])')
request POST "/policies/$POLICY_ID/simulate" "$ADMIN_A" "{\"category_id\":\"$CATEGORY_FOR_SIM\",\"amount\":\"9999.00\",\"expense_date\":\"$(date +%F)\",\"description\":\"Teste manual\"}" | python -m json.tool

heading 'S3-17: política ativa e regras vindas da API'
request GET /policies "$ADMIN_A" | python -m json.tool
request GET "/policies/$POLICY_ID/rules" "$ADMIN_A" | python -m json.tool

heading 'S3-07: suspender tenant e bloquear login/token ativo'
request PATCH "/tenants/$TENANT_A/status" "$SUPER" '{"status":"suspended"}' | python -m json.tool
SUSPENDED=1
printf 'Token ativo do Admin A deve receber HTTP 403:\n'
curl -sS -o "$TMP_DIR/suspended-token.json" -w 'HTTP %{http_code}\n' "$BASE_URL/tenants/me" -H "Authorization: Bearer $ADMIN_A"
cat "$TMP_DIR/suspended-token.json" | python -m json.tool
printf 'Novo login deve receber HTTP 401:\n'
curl -sS -o "$TMP_DIR/suspended-login.json" -w 'HTTP %{http_code}\n' -X POST "$BASE_URL/auth/login" -H 'Content-Type: application/json' -d '{"email":"admin@empresaa.com","password":"123456","tenant_cnpj":"11111111111111"}'
cat "$TMP_DIR/suspended-login.json" | python -m json.tool
printf 'Reativando tenant...\n'
request PATCH "/tenants/$TENANT_A/status" "$SUPER" '{"status":"active"}' | python -m json.tool
SUSPENDED=0
ADMIN_A_REACTIVATED=$(login '{"email":"admin@empresaa.com","password":"123456","tenant_cnpj":"11111111111111"}')
request GET /tenants/me "$ADMIN_A_REACTIVATED" | python -m json.tool

heading 'TODOS OS TESTES MANUAIS CONCLUÍDOS'
