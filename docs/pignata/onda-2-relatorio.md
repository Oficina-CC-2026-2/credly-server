# Onda 2 — S5-06 e S6-16 — Pedro Pignata

Revalidação e consolidação em 17/11/2026. Branch `codex/pignata-onda2-main`; destino `main`. Entrega vinculada à Onda 1 [PR #27](https://github.com/Oficina-CC-2026-2/credly-server/pull/27).

## Ordem de revisão e integração

Este PR é cumulativo porque a main ainda não contém a fundação S3/S4. Revisar e mesclar primeiro o PR #27. Depois a comparação deste PR conterá a Onda 2. Nenhum merge automático foi realizado. A linha de trabalho conserva as atualizações S6-01/S6-03 de `merge-Sprint-4` (`b22d897`) e a S5-02 da Mariana. Não traz Kanban, aprovação, analytics do gestor, worker nem infraestrutura de `Prototipo_Final`.

## S5-06 — Revalidação de política

`app/modules/expenses/policy_evaluation.py` chama o motor real `evaluate()` com Decimal, categoria/data finais, presença de comprovante e demais despesas do tenant/viagem. Exclui a própria despesa dos acumulados. Seleciona a versão efetiva da política pela data usando o repositório existente; o caminho comum S4 não foi alterado.

Os gatilhos ficam na aplicação confiável de `persist_receipt_ocr` e em `PATCH /expenses/{expense_id}/ocr`. Os dados finais, `policy_status`, `policy_reasons` e auditoria da correção são confirmados juntos no SQL. Baixa confiança não aplica sugestões nem reavalia valores que não foram confirmados. Sem política: conflito 409, sem confirmar dados/resultado antigos. Erro inesperado do motor propaga falha e reverte a transação, nunca produz conforme.

Novos testes desta revisão provocam falha no motor nos dois gatilhos, verificam rollback e nova tentativa; após falha Mongo→SQL, confirmam um único documento e convergência para vínculo consistente.

## S6-16 — Dashboard mínimo do Super Admin

API `GET /super-admin/dashboard`, somente `super_admin`. Retorna agregados, sem IDs de usuários/tenants, documentos brutos ou imagens. Usa bypass explícito de leitura por consulta e restaura o contexto RLS. Migration `o6f52a98c3d7` concede somente SELECT nas políticas globais necessárias.

| Métrica | Definição implementada |
| --- | --- |
| active_tenants | Status de negócio `ativo` no momento da consulta |
| failed_receipts | Notas atualmente em `falhou`/`erro`, uma por nota, todo o histórico; `erro` passa a contar quando a migration do worker existir |
| trips_by_month | Seis meses incluindo o atual UTC, por `start_date`, todos os estados, meses vazios com zero |
| generated_at | Momento UTC da consulta |

Essas definições estão no OpenAPI e na tela. Ratificação de negócio/homologação permanece com o time; não foi confundida data de criação da nota com data do evento de falha.

O Web fica em PR próprio, pois são repositórios diferentes. Tela `/app/super-admin/dashboard` com indicadores, série mensal em tabela, guarda de papel, carregamento, zero confirmado, rede/indisponibilidade, acesso negado e sessão expirada. DTO Web é manual, não apresentado como gerado. Usa ApiClient existente sem mudar armazenamento de tokens.

## Critérios e evidências

| Critério | Evidência | Status |
| --- | --- | --- |
| Reavaliar após OCR e após correção | Motor real, HTTP com JWT, releitura SQL e troca de categoria/data | Verificado |
| Status e motivos consistentes | Conforme/alerta/violacao, limpeza de motivos e duas versões de política | Verificado |
| Não somar despesa duas vezes | Limites diário e de viagem testados | Verificado |
| Falha do motor não confirma dados/auditoria | Dois testes novos, rollback e retry | Verificado |
| Integração iniciada pela foto | Worker Lucas `80af54c` ainda não chama adaptador da S5-04 | Dependência externa |
| Três agregados e seis meses completos | Banco real, dois tenants, suspenso/ativo, fronteira temporal e meses vazios | Verificado |
| Super Admin exclusivo | API sem token 401, outros papéis 403; UI bloqueia rota direta | Verificado |
| RLS restrita após leitura global | Consulta seguinte com role api_user não lê outro tenant | Verificado |
| Tela com API publicada e aceite visual | Não executado | Pendente de homologação |

## Verificações reais desta revisão

- `uv sync --locked`: passou na base atualizada.
- `uv run --no-sync alembic upgrade head`: passou; downgrade até `n5d41f87b2c6` e novo upgrade passaram.
- `S503_REAL_DATABASES=1 uv run --no-sync pytest -q --tb=short`: **229 aprovados**, um aviso Starlette/AnyIO; PostgreSQL 16, MongoDB 7 e Redis 7 próprios, sem alterar bases compartilhadas.
- Suíte focada OCR/correção/política/dashboard: **29 aprovados**.
- `uv run --no-sync python -m compileall -q app`: passou.
- API Uvicorn local real, sem substituir dependências: dashboard retornou 401 sem token, 200 Super Admin e 403 Admin/colaborador/financeiro; OpenAPI real expôs GET/PATCH OCR e dashboard.
- Web: `npm ci`, lint, typecheck, **91 testes**, build passaram. Instalação registrou 16 alertas de dependências (12 moderados e 4 altos); lockfile preservado, sem atualização ampla fora da onda.
- `git diff --check`: passou.

O workflow existente do servidor roda em PRs para main, com PostgreSQL 15. O PR #27 passou [neste job](https://github.com/Oficina-CC-2026-2/credly-server/actions/runs/44098813055/job/134092973620): 220 aprovados e 2 pulados. Esse CI não provisiona MongoDB: a prova com Mongo real acima é local, e não se afirma o contrário. Esta revisão não altera workflows; a credencial disponível não possui escopo workflow.

## Arquivos e dependências

Código servidor: `app/modules/expenses/policy_evaluation.py`, `ocr.py`, `app/presentation/http/trips.py`, `trip_schemas.py`, `super_admin_dashboard.py`, `app/main.py`; migration, testes e documentação. Código novo da onda comparável com `git diff codex/pignata-onda1-main...codex/pignata-onda2-main`.

- Lucas: integrar S5-01 → extrator S5-02 → adaptador `persist_extracted_receipt_ocr`; a existência do serviço não prova execução real de Celery/Tesseract/LLM.
- Mariana: contrato disponível e já integrado; sem nova dependência bloqueante nesta onda.
- Paracatu/Samuel e Artur: integração oficial S5-08/S6-06 necessária para S6-02. PR #13 aberto; dashboard do gestor em Prototipo_Final. O PR experimental #24 foi preservado e não é reapresentado como onda finalizada na main.
- Onda 4 depende dos achados da S6-08, não iniciada.

## Checklist manual

- [ ] Worker real processando foto sintética e consumindo extrator/persistência.
- [ ] App S5-05 lendo estados e enviando correção ao endpoint publicado.
- [ ] Super Admin conectado à API publicada, visualização de agregados, rede e expiração.
- [ ] Time ratificar janela mensal/contagem atual de falhas e restrições de correção em viagem encerrada.
- [ ] Integrar aprovação/dashboard do gestor antes de liberar S6-02 na base oficial.

Ver inventário e limites em `docs/pignata/auditoria-2026-11-17.md`. A entrega implementada/testada é distinguida de deploy e homologação.
