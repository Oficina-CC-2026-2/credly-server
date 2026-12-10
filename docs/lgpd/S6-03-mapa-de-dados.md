# S6-03 – Mapa de Dados Pessoais (LGPD)

## Papéis
- **Controladora:** a empresa cliente (tenant), que decide por que os dados de seus colaboradores são tratados (reembolso de despesas de viagem).
- **Operadora:** Credly, que trata os dados em nome do tenant.
- **Titulares:** colaboradores, gestores e financeiro de cada tenant; pessoas convidadas que ainda não aceitaram o convite.

## Inventário

| # | Dado | Onde fica | Finalidade | Base legal (LGPD art. 7º) | Quem acessa | Retenção sugerida | Proteção atual |
|---|---|---|---|---|---|---|---|
| 1 | Nome, e-mail | Postgres `user` | Identificação e login | V – execução de contrato | O próprio usuário, gestor e admin do tenant | Enquanto ativo; anonimizado a pedido (S6-15) ou 365 dias após a desativação (retenção, padrão) | RLS por tenant |
| 2 | Senha | Postgres `user.hashed_password` | Autenticação | V – execução de contrato | Ninguém (só hash) | Enquanto ativo | Hash Argon2 |
| 3 | CPF | Postgres `user.cpf` (cifrado) e `user.cpf_blind_index` (HMAC); também pode aparecer na nota e no JSON do OCR | Identificação fiscal do beneficiário do reembolso | II – obrigação legal | Financeiro e admin do tenant | Enquanto ativo; anonimizado a pedido ou 365 dias após a desativação (padrão); o CPF dentro da nota segue a retenção da nota | AES-256-GCM por campo, chave no ambiente com rotação; RLS; máscara no JSON e nos logs (S6-04) |
| 4 | Telefone | Postgres `user.phone` (cifrado) | Contato | V – execução de contrato | Gestor e admin do tenant | Enquanto ativo; anonimizado junto com a linha 1 | AES-256-GCM por campo; RLS |
| 5 | Chave PIX e tipo | Postgres `user.pix_key` (cifrada), `user.pix_key_blind_index` (HMAC), `pix_key_type` | Pagamento do reembolso | V – execução de contrato | Financeiro | Enquanto ativo; anonimizada junto com a linha 1 | AES-256-GCM por campo; RLS |
| 6 | Departamento, gestor | Postgres `user.department`, `manager_id` | Fluxo de aprovação | V – execução de contrato | Gestor e admin do tenant | Enquanto ativo | RLS |
| 7 | Convite (e-mail, nome, papel) | Postgres `invitation` | Cadastro de novos usuários | V – procedimentos preliminares ao contrato | Admin do tenant | Até aceitar ou expirar (72 h) + 30 dias (retenção, padrão) | Token salvo só como hash; link fora dos logs (S6-03) |
| 8 | Viagem (cidade, datas) | Postgres `trip` | Prestação de contas | V – execução de contrato | Colaborador, gestor, financeiro | 5 anos (a validar) | RLS |
| 9 | Despesa (valor, data, categoria) | Postgres `expense` | Reembolso | II – obrigação legal (fiscal/contábil) | Colaborador, gestor, financeiro | 5 anos (a validar) | RLS |
| 10 | Foto da nota fiscal | MinIO/S3 `{tenant_id}/receipts/` | Comprovação da despesa | II – obrigação legal | Colaborador, gestor, financeiro (URL pré-assinada, 5 min) | 5 anos (a validar); de usuário desativado, 1825 dias após a desativação (retenção, padrão): arquivo, texto do OCR e registro saem, a despesa fica | Bucket privado, URL temporária, prefixo do tenant, verificação de conteúdo (S6-01) |
| 11 | Texto extraído da nota (JSON do OCR) | MongoDB, collection de OCR (`receipt.mongo_ref_id`) | Preenchimento automático da despesa | II – obrigação legal | Colaborador, gestor, financeiro | Igual à nota (o expurgo apaga o documento junto com o arquivo) | Máscara de CPF (S6-04 – a confirmar) |
| 12 | Auditoria de políticas, de aprovações e de privacidade (anonimização, exportação, expurgo) | MongoDB, collections `policy_audit`, `approval_audit`, `privacy_audit` | Rastreabilidade de alterações e prova do atendimento a direitos | IX – legítimo interesse; VI – exercício de direitos | Admin do tenant | 1825 dias (retenção, padrão); depois a tarefa de expurgo apaga | Somente inserção; nunca guarda o dado pessoal apagado ou exportado |
| 13 | IP de quem tenta logar | Redis `auth:login:{ip}` | Bloqueio de força bruta | IX – legítimo interesse (segurança) | Ninguém (uso automático) | 15 min (TTL) | Expira sozinho |
| 14 | Tokens revogados | Redis (denylist) | Logout seguro | V – execução de contrato | Ninguém (uso automático) | Até expirar o token | Expira sozinho |
| 15 | Logs da aplicação | Saída do container | Diagnóstico e segurança | IX – legítimo interesse | Equipe técnica | 90 dias (sugestão) | Filtro LGPD (`lgpd_logging.py`) existe, mas não está ativado; mascara só CPF |
| 16 | Notificações in-app (título e texto com cidade de origem, valores e nome de quem decidiu) | MongoDB, collection `notifications` | Avisar o colaborador sobre o fluxo de aprovação | V – execução de contrato | O próprio usuário | 730 dias (retenção, padrão) | Escopo por tenant e usuário em toda consulta |
| 17 | Token de recuperação de senha | Postgres `password_reset_token` | Redefinir senha | V – execução de contrato | Ninguém (uso automático) | 1 h de validade; a linha vencida é apagada após 30 dias (retenção, padrão) | Só o hash SHA-256; uso único |

> A empresa (tenant) e seu CNPJ não são dados pessoais e ficam fora do inventário.

## Compartilhamento
| Com quem | O quê | Por quê |
|---|---|---|
| Provedor do LLM (S5-02) | Texto da nota | Extração de campos (a confirmar: provedor, região e se o texto é guardado por eles) |
| Portal da SEFAZ (S5-11) | Chave de acesso da NFC-e | Consulta da nota |
| Serviço de e-mail (S5-12) | Nome e e-mail | Notificações |

## Direitos do titular (art. 18)
| Direito | Como é atendido |
|---|---|
| Acesso e correção | Telas de perfil e endpoint `/auth/me` |
| Acesso completo e portabilidade (art. 18, II e V) | `GET /privacy/me/export`: o próprio usuário baixa um JSON com perfil, convites, viagens, despesas, referência dos comprovantes, notificações e decisões como aprovador. O admin do tenant baixa o de um usuário da empresa, a pedido, em `GET /privacy/users/{id}/export?motivo=...`. As duas formas ficam na auditoria de privacidade (só contagens). |
| Anonimização ao desligar | S6-15 (Renato) |
| Eliminação | Limitada pela obrigação fiscal: despesas e notas ficam pelo prazo legal, desvinculadas do titular. Além do pedido, a tarefa de retenção anonimiza o usuário desativado e apaga os comprovantes dele depois dos prazos configurados |

## Riscos e recomendações
1. **Link do convite no log** (`app/infrastructure/invitations.py`): `ConsoleInvitationNotifier` é o único notificador e gravava e-mail e URL com token em todos os ambientes. **Corrigido nesta issue:** link e e-mail completos só em `development`; nos demais, e-mail mascarado e sem link. O envio real do convite por e-mail depende da S5-12.
2. **Chave PIX, CPF e telefone sem criptografia em repouso**: **resolvido.** Cifra AES-256-GCM por campo, chave no ambiente (seção Operação). A API não devolve esses campos fora da exportação do titular.
3. **Sem rotina de exclusão por prazo**: **resolvido, mas desligado por padrão.** A tarefa diária existe; só apaga com `CREDLY_RETENTION_ENABLED=true` e `CREDLY_RETENTION_DRY_RUN=false`. Os prazos padrão são sugestões conservadoras e precisam de validação do cliente e do encarregado (DPO).
4. **Nota fiscal pode conter dados de terceiros** (nome do estabelecimento, CPF na nota): manter o mesmo nível de proteção da nota inteira.
5. **Recomendações da S6-01** sobre a leitura da nota sem checagem de dono também reduzem a exposição desses dados.
6. **Filtro LGPD inativo**: `apply_lgpd_log_filter()` não é chamado em lugar nenhum, então nenhum log é mascarado. Além disso, o filtro só cobre CPF (não e-mail, telefone ou chave PIX em texto livre). Ativação no escopo da S6-04.

## A confirmar
- [ ] Mariana (S6-04): ativar o filtro LGPD e definir os campos do JSON do OCR que levam máscara.
- [x] Renato (S6-15): o que a anonimização apaga ou mascara. `POST /users/{id}/anonymize` (só admin, só usuário já desativado) troca nome e e-mail por valores fixos (`Titular anonimizado`, `titular-<id>@anonimizado.invalid`), apaga CPF, telefone, chave PIX, departamento e gestor (linhas 1 e 3 a 6), troca a senha por uma aleatória e anonimiza os convites do titular (linha 7). Viagens, despesas, notas e JSON do OCR (linhas 8 a 11) ficam, desvinculados do titular. A ação vai para a collection `privacy_audit`, sem o dado apagado.
- [ ] Mariana (S5-02): provedor do LLM e política de retenção dele.
- [ ] Samuel (S5-12): notificador de e-mail real para convites.
- [ ] Cliente e encarregado (DPO): validar os prazos padrão da retenção (365 dias para usuário desativado, 1825 para comprovantes e auditoria, 30 para tokens e convites vencidos, 730 para notificações) antes de ligar `CREDLY_RETENTION_ENABLED` fora da simulação.
- [ ] Operação: guardar as chaves `CREDLY_PII_*` num cofre, com cópia fora do servidor (sem elas CPF, telefone e chave PIX não voltam) e definir a periodicidade da rotação.
- [ ] Operação: os backups do banco e do armazenamento mantêm o que o expurgo apagou até o backup vencer; definir a retenção dos backups no mesmo prazo.

## Operação

### Cifra em repouso de CPF, telefone e chave PIX
- **O que é:** `user.cpf`, `user.phone` e `user.pix_key` ficam no banco como `enc:v1:<id da chave>:<carga>` (AES-256-GCM, nonce aleatório, o nome do campo entra como dado autenticado: texto cifrado copiado para outra coluna não decifra). A aplicação continua lendo e gravando texto puro; a cifra é transparente no modelo (`EncryptedString`).
- **Chaves (ambiente, nunca no código nem no banco):** `CREDLY_PII_ENCRYPTION_KEYS` é um chaveiro `id:chave,id:chave` (a primeira cifra, todas decifram) e `CREDLY_PII_BLIND_INDEX_KEY` é a chave do índice cego. Gere cada chave com `python -c 'import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())'`. Em `production` a API e a migração recusam subir sem elas. Em `development` e `test` vale uma chave pública de desenvolvimento (com aviso no log): nunca use dado real assim.
- **Busca e unicidade:** o texto cifrado não serve para `WHERE`. `user.cpf_blind_index` e `user.pix_key_blind_index` guardam o HMAC-SHA256 do valor normalizado (CPF só com dígitos; PIX sem espaços e em minúsculas), com índice por `(tenant_id, índice)`. Hoje nenhuma rota busca por CPF, telefone ou chave PIX e não há restrição de unicidade; quando houver, filtre por `User.cpf_blind_index == get_field_cipher().blind_index(valor, context="user.cpf")`.
- **Migração `b4155b3df1e0`:** cifra os dados existentes (a varredura passa por cada tenant com o RLS), cria os índices e `user.deactivated_at`. O `downgrade` decifra tudo de volta e exige as mesmas chaves (sem elas, falha e desfaz tudo). Deploy: coloque as chaves no `.env` **antes** de rodar `alembic upgrade head`.
- **Troca de chave (rotação):** (1) gere a chave nova; (2) coloque-a na frente do chaveiro, mantendo as antigas (`CREDLY_PII_ENCRYPTION_KEYS=k2:<nova>,k1:<antiga>`) e reinicie a API e os workers; (3) rode `python -m app.db.rotate_pii_keys --dry-run` e depois sem `--dry-run` (uma transação; imprime só contagens). A rotina usa a credencial do dono do schema (`CREDLY_DATABASE_URL`), que a API, o worker e o beat não têm; em homologação, rode-a no serviço `migrate`, que tem essa credencial e as chaves: `docker compose -f docker-compose.homolog.yml run --rm migrate python -m app.db.rotate_pii_keys --dry-run`; (4) só então tire `k1` do chaveiro. A mesma rotina recalcula os índices cegos, então vale também depois de trocar `CREDLY_PII_BLIND_INDEX_KEY`.
- **Perda de chave:** sem a chave, os valores cifrados não voltam. Guarde as chaves em um cofre, com cópia fora do servidor.

### Exportação do titular
`GET /privacy/me/export` (qualquer usuário de empresa) e `GET /privacy/users/{user_id}/export?motivo=` (admin do tenant). Resposta em JSON com `Content-Disposition: attachment` e `Cache-Control: no-store`. A auditoria é gravada antes da resposta: se falhar, nada é devolvido. O documento traz o perfil (CPF, telefone e chave PIX decifrados), convites, viagens e despesas, e, por comprovante, as referências do arquivo (chave de armazenamento, SHA-256, chave de acesso da NFC-e), os dados lidos e o **texto do OCR guardado no MongoDB** (`comprovante.ocr`: texto, resposta do leitor e extração; o CPF já vem mascarado da gravação). Traz também as notificações, as decisões que o titular tomou como aprovador e a **trilha de auditoria sobre ele** (`trilha_de_auditoria`, do mais recente ao mais antigo, até 5.000 registros por origem; `trilha_de_auditoria_truncada` avisa se algum corte houve): `approval_audit` (decisões sobre as viagens e despesas dele e as que ele tomou), `privacy_audit` (exportações e anonimização dele) e `policy_audit` (políticas que ele alterou, se admin). Os registros de auditoria citam quem agiu só pelo id. A trilha é lida antes de registrar a exportação em curso, então esta aparece na próxima. Se o MongoDB não responder, a exportação devolve 503 em vez de sair incompleta (e nada é registrado). `nao_incluido` lista o que fica de fora: os arquivos das notas (saem por URL pré-assinada), logs da aplicação, sinais internos de antifraude (o colaborador também não os vê na API) e hash da senha, com a forma de pedir ao encarregado.

### Retenção e expurgo
Tarefa `retention.purge_expired_data`, agendada todo dia às 03:30 UTC no Celery Beat (o `beat` e o `worker` do Compose a carregam). **Nada é apagado sem habilitar:**

| Variável | Padrão | Efeito |
|---|---|---|
| `CREDLY_RETENTION_ENABLED` | `false` | Trava mestra. Falso: a tarefa termina na hora, sem ler nem apagar nada |
| `CREDLY_RETENTION_DRY_RUN` | `true` | Verdadeiro: só relata no log do worker (candidatos e ids), sem alterar nada |
| `CREDLY_RETENTION_BATCH_SIZE` | `500` | Máximo de itens por tipo e por tenant a cada execução; o resto fica para a seguinte |
| `CREDLY_RETENTION_DEACTIVATED_USER_DAYS` | `365` | Usuário desativado há mais dias que isto tem os dados pessoais anonimizados (mesma anonimização do pedido do titular, S6-15) e os convites dele também |
| `CREDLY_RETENTION_RECEIPT_DAYS` | `1825` | Comprovantes de usuário desativado há mais dias que isto: apaga o arquivo no armazenamento, o texto do OCR no MongoDB e o registro; a despesa (valor, data, categoria) fica |
| `CREDLY_RETENTION_EXPIRED_TOKEN_DAYS` | `30` | Tokens de recuperação de senha e convites vencidos há mais dias que isto |
| `CREDLY_RETENTION_AUDIT_DAYS` | `1825` | Documentos de `policy_audit` e `approval_audit` mais antigos que isto |
| `CREDLY_RETENTION_PRIVACY_AUDIT_DAYS` | `1825` | Documentos de `privacy_audit` mais antigos que isto |
| `CREDLY_RETENTION_NOTIFICATION_DAYS` | `730` | Notificações mais antigas que isto |

Prazo `0` desliga o tipo. A contagem dos dias de um usuário começa em `user.deactivated_at`, gravado ao desativar; quem já estava desativado antes da migração começou a contar na data dela. Usuário desativado sem essa data nunca é tratado.

**Como ligar com segurança:** (1) `CREDLY_RETENTION_ENABLED=true` com `DRY_RUN=true` e acompanhe o log do worker (`Retenção [tipo] tenant: candidatos=... processados=0`); (2) confira com o cliente e o encarregado; (3) `DRY_RUN=false`. Execução manual, no container do worker: `python -m app.modules.retention --dry-run` ou `--execute` (esta exige `ENABLED=true`).

**Registro:** cada execução real grava um documento por tenant e tipo (e um por collection do MongoDB) em `privacy_audit`: ator `sistema:retencao`, prazo, data de corte, quantidade e ids dos registros (nunca o dado pessoal). A anonimização só é confirmada depois que o registro é gravado. Uma falha num tipo ou tenant não para os outros e aparece no log e no relatório; comprovante cujo arquivo não pôde ser apagado continua listado e é tentado de novo na execução seguinte.

**Fora do alcance:** backups, logs da aplicação e o que já foi copiado para fora do Credly (e-mails, provedor do LLM).
