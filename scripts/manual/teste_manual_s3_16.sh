#!/usr/bin/env bash
set -euo pipefail

base_url="${BASE_URL:-http://localhost:8000}"
out_dir=$(mktemp -d)
trap 'rm -rf "$out_dir"' EXIT

login_response=$(curl --fail-with-body -sS -X POST "$base_url/auth/login" \
  -H "Content-Type: application/json" \
  -d '{"email":"admin@empresaa.com","password":"123456","tenant_cnpj":"11111111111111"}')

access_token=$(printf '%s' "$login_response" | python -c 'import json,sys; print(json.load(sys.stdin)["access_token"])')

policies=$(curl --fail-with-body -sS "$base_url/policies" \
  -H "Authorization: Bearer $access_token")
next_version=$(printf '%s' "$policies" | python -c 'import json,sys; items=json.load(sys.stdin); print(max((p["versao"] for p in items), default=0) + 1)')

printf 'Login concluído. Criando política de auditoria na versão %s...\n' "$next_version"

curl --fail-with-body -sS -X POST "$base_url/policies" \
  -H "Authorization: Bearer $access_token" \
  -H "Content-Type: application/json" \
  -d "{\"nome\":\"Política manual de auditoria\",\"versao\":$next_version,\"vigente_desde\":\"2030-01-01\",\"ativa\":false}" \
  | tee "$out_dir/nova-politica.json" \
  | python -m json.tool

policy_id=$(python -c 'import json,sys; print(json.load(open(sys.argv[1]))["id"])' "$out_dir/nova-politica.json")

printf '\nPolítica criada: %s\n' "$policy_id"
printf 'Registros de auditoria:\n'

curl --fail-with-body -sS "$base_url/policies/$policy_id/audit" \
  -H "Authorization: Bearer $access_token" \
  | tee "$out_dir/auditoria.json" \
  | python -m json.tool
