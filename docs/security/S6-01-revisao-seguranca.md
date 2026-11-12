# S6-01 – Revisão de segurança da API

## Escopo
Rate limit do login, CORS, headers HTTP e validação de upload de notas.

## Já estava adequado
- **Rate limit do login** (`app/infrastructure/rate_limit.py`): script Lua atômico no Redis; 5 falhas por IP em 15 min bloqueiam por 15 min; resposta 429 com `Retry-After`.
- **Login**: mesma mensagem para e-mail inexistente e senha errada (evita enumeração de usuários); `Cache-Control: no-store` na resposta com tokens.
- **CORS**: origens via `CREDLY_CORS_ALLOWED_ORIGINS`, sem `*`, `allow_credentials=False`; regex de localhost só fora de produção.
- **Swagger/ReDoc** desligados em produção.
- **Erros 422** não devolvem o valor rejeitado.
- **Upload**: URL pré-assinada com `Content-Type` e `Content-Length` assinados (máx. 10 MB, JPEG/PNG/PDF), expiração até 15 min, chave com prefixo do tenant e leitura validada por regex.

## Corrigido nesta issue
| Problema | Correção |
|---|---|
| Ausência de headers de segurança | `SecurityHeadersMiddleware`: nosniff, X-Frame-Options, Referrer-Policy, Permissions-Policy, COOP, CORP, CSP restrito e `no-store` (exceto docs), HSTS via `CREDLY_SECURITY_HSTS_ENABLED` |
| IP do proxy usado no rate limit | Uvicorn com `--proxy-headers`; IPs confiáveis via `FORWARDED_ALLOW_IPS` |
| Header `server: uvicorn` exposto | `--no-server-header` |
| Conteúdo do arquivo não verificado | `verify_receipt_content`: lê os primeiros 2 KB e confere magic bytes × extensão antes do OCR |

## Recomendações pendentes (fora do escopo)
1. **Limite só por IP**: usuários atrás do mesmo NAT (escritório do cliente) compartilham o bloqueio, e ataque distribuído contra uma conta não é limitado. Sugestão: segundo contador por e-mail, com limite maior.
2. **`idempotency_key` define a chave do objeto**: um colaborador que conheça a chave de outro do mesmo tenant pode gerar URL de upload para ela e sobrescrever a nota. Sugestão: incluir o `user_id` na chave ou registrar o dono no banco.
3. **Leitura de nota sem checagem de dono**: qualquer usuário do tenant que conheça a chave obtém a URL de leitura. Sugestão: checar se a nota pertence ao usuário ou se ele é gestor/aprovador.
4. **Ambiente de homologação**: `environment` aceita só `development|test|production`. Rodar a homologação como `development` expõe o Swagger e aceita qualquer origem localhost. Definir explicitamente, ou criar o valor `staging`.

## Variáveis novas
| Variável | Dev | Homologação/Prod |
|---|---|---|
| `CREDLY_SECURITY_HSTS_ENABLED` | `false` | `true` |
| `FORWARDED_ALLOW_IPS` | (padrão) | IP/rede do proxy — nunca `*` com a porta exposta |
| `CREDLY_OBJECT_STORAGE_INTERNAL_ENDPOINT` | `http://minio:9000` | endpoint do storage visto de dentro da rede (worker) |
