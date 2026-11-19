# S6-03 – Mapa de Dados Pessoais (LGPD)

## Papéis
- **Controladora:** a empresa cliente (tenant), que decide por que os dados de seus colaboradores são tratados (reembolso de despesas de viagem).
- **Operadora:** Credly, que trata os dados em nome do tenant.
- **Titulares:** colaboradores, gestores e financeiro de cada tenant; pessoas convidadas que ainda não aceitaram o convite.

## Inventário

| # | Dado | Onde fica | Finalidade | Base legal (LGPD art. 7º) | Quem acessa | Retenção sugerida | Proteção atual |
|---|---|---|---|---|---|---|---|
| 1 | Nome, e-mail | Postgres `user` | Identificação e login | V – execução de contrato | O próprio usuário, gestor e admin do tenant | Enquanto ativo; anonimizar ao desligar (S6-15) | RLS por tenant |
| 2 | Senha | Postgres `user.hashed_password` | Autenticação | V – execução de contrato | Ninguém (só hash) | Enquanto ativo | Hash Argon2 |
| 3 | CPF | Postgres `user.cpf`; também pode aparecer na nota e no JSON do OCR | Identificação fiscal do beneficiário do reembolso | II – obrigação legal | Financeiro e admin do tenant | 5 anos após o último reembolso (a validar) | RLS; máscara no JSON e nos logs (S6-04) |
| 4 | Telefone | Postgres `user.phone` | Contato | V – execução de contrato | Gestor e admin do tenant | Enquanto ativo | RLS |
| 5 | Chave PIX e tipo | Postgres `user.pix_key`, `pix_key_type` | Pagamento do reembolso | V – execução de contrato | Financeiro | Enquanto ativo | RLS (**sem criptografia em repouso**) |
| 6 | Departamento, gestor | Postgres `user.department`, `manager_id` | Fluxo de aprovação | V – execução de contrato | Gestor e admin do tenant | Enquanto ativo | RLS |
| 7 | Convite (e-mail, nome, papel) | Postgres `invitation` | Cadastro de novos usuários | V – procedimentos preliminares ao contrato | Admin do tenant | Até aceitar ou expirar (72 h) + 30 dias (sugestão) | Token salvo só como hash; link fora dos logs (S6-03) |
| 8 | Viagem (cidade, datas) | Postgres `trip` | Prestação de contas | V – execução de contrato | Colaborador, gestor, financeiro | 5 anos (a validar) | RLS |
| 9 | Despesa (valor, data, categoria) | Postgres `expense` | Reembolso | II – obrigação legal (fiscal/contábil) | Colaborador, gestor, financeiro | 5 anos (a validar) | RLS |
| 10 | Foto da nota fiscal | MinIO/S3 `{tenant_id}/receipts/` | Comprovação da despesa | II – obrigação legal | Colaborador, gestor, financeiro (URL pré-assinada, 5 min) | 5 anos (a validar) | Bucket privado, URL temporária, prefixo do tenant, verificação de conteúdo (S6-01) |
| 11 | Texto extraído da nota (JSON do OCR) | MongoDB, collection de OCR (`receipt.mongo_ref_id`) | Preenchimento automático da despesa | II – obrigação legal | Colaborador, gestor, financeiro | Igual à nota | Máscara de CPF (S6-04 – a confirmar) |
| 12 | Auditoria de políticas | MongoDB, collection de auditoria | Rastreabilidade de alterações | IX – legítimo interesse; VI – exercício de direitos | Admin do tenant | 5 anos (a validar) | Somente inserção |
| 13 | IP de quem tenta logar | Redis `auth:login:{ip}` | Bloqueio de força bruta | IX – legítimo interesse (segurança) | Ninguém (uso automático) | 15 min (TTL) | Expira sozinho |
| 14 | Tokens revogados | Redis (denylist) | Logout seguro | V – execução de contrato | Ninguém (uso automático) | Até expirar o token | Expira sozinho |
| 15 | Logs da aplicação | Saída do container | Diagnóstico e segurança | IX – legítimo interesse | Equipe técnica | 90 dias (sugestão) | Filtro LGPD (`lgpd_logging.py`) existe, mas não está ativado; mascara só CPF |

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
| Anonimização ao desligar | S6-15 (Renato) |
| Eliminação | Limitada pela obrigação fiscal: despesas e notas ficam pelo prazo legal, desvinculadas do titular |

## Riscos e recomendações
1. **Link do convite no log** (`app/infrastructure/invitations.py`): `ConsoleInvitationNotifier` é o único notificador e gravava e-mail e URL com token em todos os ambientes. **Corrigido nesta issue:** link e e-mail completos só em `development`; nos demais, e-mail mascarado e sem link. O envio real do convite por e-mail depende da S5-12.
2. **Chave PIX e CPF sem criptografia em repouso**: avaliar criptografar as colunas ou restringir as respostas da API (mostrar só os últimos dígitos).
3. **Sem rotina de exclusão por prazo**: nenhum job apaga dados vencidos. Criar uma tarefa periódica (Celery Beat) depois de definir os prazos com o cliente.
4. **Nota fiscal pode conter dados de terceiros** (nome do estabelecimento, CPF na nota): manter o mesmo nível de proteção da nota inteira.
5. **Recomendações da S6-01** sobre a leitura da nota sem checagem de dono também reduzem a exposição desses dados.
6. **Filtro LGPD inativo**: `apply_lgpd_log_filter()` não é chamado em lugar nenhum, então nenhum log é mascarado. Além disso, o filtro só cobre CPF (não e-mail, telefone ou chave PIX em texto livre). Ativação no escopo da S6-04.

## A confirmar
- [ ] Mariana (S6-04): ativar o filtro LGPD e definir os campos do JSON do OCR que levam máscara.
- [x] Renato (S6-15): o que a anonimização apaga ou mascara. `POST /users/{id}/anonymize` (só admin, só usuário já desativado) troca nome e e-mail por valores fixos (`Titular anonimizado`, `titular-<id>@anonimizado.invalid`), apaga CPF, telefone, chave PIX, departamento e gestor (linhas 1 e 3 a 6), troca a senha por uma aleatória e anonimiza os convites do titular (linha 7). Viagens, despesas, notas e JSON do OCR (linhas 8 a 11) ficam, desvinculados do titular. A ação vai para a collection `privacy_audit`, sem o dado apagado.
- [ ] Mariana (S5-02): provedor do LLM e política de retenção dele.
- [ ] Samuel (S5-12): notificador de e-mail real para convites.
- [ ] Cliente: prazos de retenção (sugestão de 5 anos para documentos fiscais).
