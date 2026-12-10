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
| Conteúdo do arquivo não verificado | **Não estava corrigido na época; corrigido depois (ver abaixo).** A função `verify_receipt_content` foi escrita (lê os primeiros 2 KB e confere magic bytes × extensão), mas nenhum código a chamava: um `.txt` enviado como `image/jpeg` foi aceito num teste ao vivo. Esta linha afirmava que a conferência acontecia antes do OCR, e isso não era verdade. |

## Correção de uploads (verificação de conteúdo e dono da nota)

A avaliação técnica seguinte mostrou que a verificação de conteúdo da tabela acima não estava ligada e que a
leitura da nota não conferia o dono (recomendação 3). Agora:

- **Conteúdo conferido nos bytes que o servidor usa.** `S3ReceiptStorage.fetch_verified_receipt` lê o objeto
  pelo endereço interno do armazenamento, confere os magic bytes (JPEG, PNG ou PDF) contra a extensão da
  chave (que nasce do tipo declarado no envio) e o limite de tamanho, e calcula o SHA-256. Se não bater, o
  objeto é **apagado do armazenamento** e o envio é recusado (422). `download_receipt`, que o worker de OCR
  chama para toda nota, passa por ele: nada que não seja JPEG, PNG ou PDF de verdade chega ao Tesseract.
- **Confirmação explícita do envio.** `POST /uploads/receipts/confirm` faz a mesma conferência a pedido do app,
  depois do `PUT` e antes de registrar a despesa, e responde 422 na hora (em vez de a falha aparecer só no OCR).
- **Envio interno do servidor** (`upload_receipt`, usado pelo seed) confere o conteúdo antes do `PUT`.
- **Dono da nota.** `POST /uploads/receipts/read` só entrega a URL se a nota pertence a uma viagem do
  colaborador; admin e financeiro do tenant leem as do tenant. Quem não pode recebe 404, igual a nota
  inexistente. Chave sem comprovante vinculado também é 404 para todos.
- **SHA-256 no comprovante.** `receipt.content_sha256`, calculado pelo servidor; o cliente nunca informa o hash.
- **Dono do objeto (recomendação 2, resolvida).** Ver a seção seguinte.

Limites que continuam: a URL de envio vale 5 minutos e pode ser reutilizada nesse prazo, então um objeto pode ser
regravado depois da conferência. Por isso o OCR confere de novo os bytes que vai ler. O próprio dono também pode
regravar o objeto dele nesse prazo (e depois dele, pedindo outra URL com a mesma `idempotency_key`); o SHA-256
guardado no comprovante é o que a antifraude compara.

## Dono do objeto da nota (recomendação 2)

**Problema.** A chave do objeto era `<tenant>/receipts/<idempotency_key>.<ext>`. Um colaborador que soubesse a
`idempotency_key` de outro do mesmo tenant gerava a URL de envio dessa chave e sobrescrevia a nota dele. E
`POST /trips/{id}/expenses` aceitava qualquer `object_key` com o prefixo do tenant, então ele também vinculava à
própria despesa o arquivo que o outro tinha enviado (e `POST /uploads/receipts/confirm` deixava qualquer
colaborador conferir, e portanto fazer o servidor apagar, o envio pendente de outro).

**Correção** (`app/presentation/http/receipt_ownership.py`, sem coluna nova e sem mudar o formato da chave).
O dono vai assinado dentro do UUID da chave: os 16 bytes são um nonce de 8 bytes e uma tag de 8 bytes
(`HMAC-SHA256(subchave do segredo do armazenamento, "tag" | tenant | colaborador | nonce)`), com versão 4 e
variante RFC 4122 forçadas (60 + 62 bits livres). A chave continua `<tenant>/receipts/<uuid v4>.<ext>`, então a
leitura, o OCR, o seed e o app, que usa a `object_key` devolvida sem montá-la, seguem iguais.

- **Envio.** `POST /uploads/receipts` monta o UUID com o `user_id` do token. Com `idempotency_key` o nonce é
  derivado de (tenant, colaborador, chave): o mesmo colaborador recebe sempre a mesma `object_key` (repetição da
  fila offline); outro colaborador, ou outro tenant, com a mesma chave recebe outra, nunca a do primeiro. A chave
  do objeto deixou de ser a `idempotency_key`.
- **Vínculo.** `create_expense` chama `require_receipt_owner(request, user, body.object_key)`: se a chave não foi
  emitida para esse colaborador, `422` com a mesma mensagem para chave de outro colaborador, chave antiga ou
  chave inventada (quem pergunta não descobre se o objeto alheio existe nem se já foi vinculado) e sem ler o
  armazenamento. A troca de nota em `update_expense` (PATCH) faz a mesma conferência
  (`test_b_cannot_attach_the_object_of_a_by_editing_his_expense`).
- **Confirmação.** `POST /uploads/receipts/confirm` só confere objeto ainda sem comprovante se a chave foi
  emitida para quem pede (senão `404`, sem tocar no armazenamento); com comprovante, continua valendo o dono da
  viagem.

**Alternativas avaliadas.** `user_id` no caminho (`<tenant>/receipts/<user_id>/<uuid>`, a sugestão original) é a
mais simples de auditar, mas obriga a mudar a regex de leitura de `app/core/object_storage.py` e o formato que
o app e o seed já usam. Registrar o dono no banco exige coluna ou tabela nova (migração), e o objeto nasce antes
de existir o `Receipt`, então ainda precisaria de uma tabela de envios. A tag assinada fecha as duas pontas sem
estado novo.

**Compatibilidade.** Comprovantes já registrados continuam lidos pela `object_key` guardada (a leitura confere o
dono pela viagem, não pela chave), inclusive os do seed. Só NOVOS vínculos e confirmações exigem a chave no
formato novo: um objeto enviado antes desta correção e ainda não vinculado precisa ser reenviado (pedir a URL de
novo com a mesma `idempotency_key` e enviar o arquivo outra vez). O segredo é o
`CREDLY_OBJECT_STORAGE_SECRET_KEY`; trocá-lo invalida só os envios ainda não vinculados (os vinculados seguem
legíveis). A tag tem 62 bits: sem o segredo, forjar uma chave de outro colaborador é inviável.

**Testes.** `tests/test_receipt_upload_ownership.py`: o ataque (B pede a URL com a `idempotency_key` de A e B
vincula o objeto de A) falha, A continua funcionando, a repetição do mesmo colaborador devolve a mesma
`object_key`, chaves antigas não iniciam vínculo mas continuam legíveis, e há um controle que roda o roteiro com
a lógica anterior e mostra o ataque dando certo.

## Recomendações pendentes (fora do escopo)
1. **Limite só por IP**: usuários atrás do mesmo NAT (escritório do cliente) compartilham o bloqueio, e ataque distribuído contra uma conta não é limitado. Sugestão: segundo contador por e-mail, com limite maior.
2. ~~**`idempotency_key` define a chave do objeto**~~ **Resolvida** (ver "Dono do objeto da nota"): a chave do objeto leva o dono assinado e o vínculo à despesa confere o dono.
3. ~~**Leitura de nota sem checagem de dono**~~ **Resolvida** (ver "Correção de uploads"): `POST /uploads/receipts/read` confere o dono.
4. **Ambiente de homologação**: `environment` aceita só `development|test|production`. Rodar a homologação como `development` expõe o Swagger e aceita qualquer origem localhost. Definir explicitamente, ou criar o valor `staging`.

## Variáveis novas
| Variável | Dev | Homologação/Prod |
|---|---|---|
| `CREDLY_SECURITY_HSTS_ENABLED` | `false` | `true` |
| `FORWARDED_ALLOW_IPS` | (padrão) | IP/rede do proxy — nunca `*` com a porta exposta |
| `CREDLY_OBJECT_STORAGE_INTERNAL_ENDPOINT` | `http://minio:9000` | endpoint do storage visto de dentro da rede (worker) |
