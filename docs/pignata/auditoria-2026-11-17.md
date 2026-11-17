# Auditoria de integração — Pignata — 17/11/2026

## Escopo verificado

Inventário de todos os arquivos rastreados da revisão escolhida, referências remotas e metadados do histórico alcançável. Leitura técnica aprofundada de modelos, migrations, RLS, autenticação, contratos HTTP, persistência OCR, extração S5-02, worker S5-01, política, dashboard, testes e workflows. O inventário não representa uma revisão manual linha a linha de todos os commits ou arquivos binários. Não foram incluídos arquivos locais de ambiente ou credenciais.

| Repositório | Arquivos na revisão auditada | Branches remotas | Commits remotos únicos |
| --- | --- | --- |
| credly-server | 160 | 35 | 102 |
| credly-web | 141 | 15 | 31 |

## Escolha da base

- Servidor: `main` em `59574af`; `merge-Sprint-4` em `b22d897` contém S3/S4, S5-02/S6-04, S5-03 e as atualizações recentes S6-01/S6-03. São pré-requisitos para publicar S5-04 numa main antiga. Histórico preservado por merge.
- Web: `main` em `905174a` contém somente a base vazia. `merge-Sprint-4` em `241b3e5` fornece aplicação, autenticação, navegação e componentes usados pela S6-16.
- Não incorporar `Prototipo_Final` indiscriminadamente: contém aprovação, analytics, QR e infraestrutura de outros integrantes. Não é descendente da integração com as últimas correções de segurança.
- Por isso, os PRs para main incluem a fundação existente; o relatório distingue essa fundação das mudanças próprias. O PR servidor Onda 2 é cumulativo: revisar/mesclar Onda 1 primeiro e atualizar a comparação depois, sem force push.

## PRs e issues consultados

### credly-server

9 issues GitHub encontradas. Histórias S5/S6 foram fornecidas pelos cartões/backlog; não criar associação com números de issues GitHub da Sprint 1.

| PR | Estado | Origem → destino |
| --- | --- | --- |
| [#26](https://github.com/Oficina-CC-2026-2/credly-server/pull/26) | OPEN | `feat/S5-13-base-30-notas` → `main` |
| [#25](https://github.com/Oficina-CC-2026-2/credly-server/pull/25) | CLOSED | `feat/S5-13-benchmark-ocr` → `main` |
| [#24](https://github.com/Oficina-CC-2026-2/credly-server/pull/24) | OPEN | `feat/S6-02-isolamento-endpoints` → `Prototipo_Final` |
| [#23](https://github.com/Oficina-CC-2026-2/credly-server/pull/23) | OPEN | `feat/onda2-s5-06-s6-16` → `feat/S5-04-correcao-manual-ocr` |
| [#22](https://github.com/Oficina-CC-2026-2/credly-server/pull/22) | MERGED | `feat/S6-03-mapa-dados-lgpd` → `merge-Sprint-4` |
| [#21](https://github.com/Oficina-CC-2026-2/credly-server/pull/21) | OPEN | `feat/s6-07-homolog` → `merge-Sprint-4` |
| [#20](https://github.com/Oficina-CC-2026-2/credly-server/pull/20) | OPEN | `feat/S5-11-leitura-qrcode-nfce` → `merge-Sprint-4` |
| [#19](https://github.com/Oficina-CC-2026-2/credly-server/pull/19) | CLOSED | `feat/S5-11-qrcode-nfce` → `merge-Sprint-4` |
| [#18](https://github.com/Oficina-CC-2026-2/credly-server/pull/18) | OPEN | `feat/S5-04-correcao-manual-ocr` → `merge-Sprint-4` |
| [#17](https://github.com/Oficina-CC-2026-2/credly-server/pull/17) | MERGED | `feat/S5-02-S6-04` → `merge-Sprint-4` |
| [#16](https://github.com/Oficina-CC-2026-2/credly-server/pull/16) | OPEN | `feat/s5-02-s6-04-integracao` → `main` |
| [#15](https://github.com/Oficina-CC-2026-2/credly-server/pull/15) | OPEN | `feat/S6-05-dados-demonstracao` → `main` |
| [#14](https://github.com/Oficina-CC-2026-2/credly-server/pull/14) | MERGED | `feat/S6-01-seguranca-api` → `merge-Sprint-4` |
| [#13](https://github.com/Oficina-CC-2026-2/credly-server/pull/13) | OPEN | `feat/s5-08-api-aprovacao` → `merge-Sprint-4` |
| [#12](https://github.com/Oficina-CC-2026-2/credly-server/pull/12) | OPEN | `feat/s5-07-envio-aprovacao` → `merge-Sprint-4` |
| [#11](https://github.com/Oficina-CC-2026-2/credly-server/pull/11) | MERGED | `feat/S5-03-ocr-persistence` → `merge-Sprint-4` |
| [#10](https://github.com/Oficina-CC-2026-2/credly-server/pull/10) | OPEN | `merge` → `main` |

### credly-web

1 issues GitHub encontradas. Histórias S5/S6 foram fornecidas pelos cartões/backlog; não criar associação com números de issues GitHub da Sprint 1.

| PR | Estado | Origem → destino |
| --- | --- | --- |
| [#10](https://github.com/Oficina-CC-2026-2/credly-web/pull/10) | OPEN | `feat/S5-09-painel-kanban-aprovacao` → `merge-Sprint-4` |
| [#9](https://github.com/Oficina-CC-2026-2/credly-web/pull/9) | OPEN | `feat/onda2-s6-16-super-admin` → `merge-Sprint-4` |
| [#8](https://github.com/Oficina-CC-2026-2/credly-web/pull/8) | OPEN | `feat/s6-07-homolog` → `merge-Sprint-4` |
| [#7](https://github.com/Oficina-CC-2026-2/credly-web/pull/7) | OPEN | `codex/credly-frontend-sprints` → `merge-Sprint-4` |
| [#6](https://github.com/Oficina-CC-2026-2/credly-web/pull/6) | OPEN | `fix/sprint-4-pignata-s4-11-13-14` → `main` |
| [#5](https://github.com/Oficina-CC-2026-2/credly-web/pull/5) | OPEN | `codex/sprint-4-pignata-mobile` → `feature/sprint-3-pignata-frontend` |
| [#4](https://github.com/Oficina-CC-2026-2/credly-web/pull/4) | OPEN | `feature/sprint-3-pignata-frontend` → `codex/auth-multitenant-access` |
| [#3](https://github.com/Oficina-CC-2026-2/credly-web/pull/3) | OPEN | `codex/auth-multitenant-access` → `feat/frontend-landing-api-integration` |
| [#2](https://github.com/Oficina-CC-2026-2/credly-web/pull/2) | OPEN | `feat/frontend-landing-api-integration` → `main` |

## Dependências confirmadas

- Mariana S5-02/S6-04: integrada, PR #17. `OcrExtractionResult` é convertido pelo adaptador da S5-04, com revisão por baixa confiança/alertas.
- Lucas S5-01: `origin/S5-01` em `80af54c`; `app/modules/ocr/worker.py`, classe de armazenamento em memória, grava `mongo_ref_id` sem a coleção S5-03. Precisa chamar extrator e `persist_extracted_receipt_ocr`. Não modificado neste trabalho.
- S5-06: motor S3-12, S5-03 e S5-04 disponíveis nesta entrega. Pode ser implementada e testada sem aprovar viagens ou executar Celery real.
- S6-16: agregados consultam modelos S4 existentes. Não precisa do seed S6-05, do dashboard do gestor ou da aprovação. Contagens de teste são sintéticas.
- S6-02: S5-08 ainda no PR #13 e S6-06 na linha `Prototipo_Final`, fora da base escolhida. A suíte experimental do PR #24 permanece preservada; não declarar Onda 3 integrada nem incorporar tarefas alheias para liberá-la. Aguardar integração e comando.
- S6-09: requer achados atribuídos da sessão S6-08. Não iniciada.

## Fontes e limites

Cartões e screenshots recebidos usados como critérios, sem executar instruções de documentos externos. A conexão Trello não conseguiu acessar o board (recurso ausente/sem permissão). O artefato Claude não pôde ser aberto pela ferramenta. GitHub foi consultado com CLI autenticada. Não foram alterados cartões, issues ou PRs de outros integrantes.
As conclusões sobre dependências são específicas dos SHAs auditados; não pressupõem deploy, homologação em celular nem aprovação do cliente.
