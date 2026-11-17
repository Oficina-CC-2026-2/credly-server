# Onda 1 — S5-03 e S5-04 — Pedro Pignata

Revalidação em 17/11/2026. Destino solicitado: `main`. Branch: `codex/pignata-onda1-main`.

## Implementação por história

### S5-03 — Persistência do OCR

Preservada a entrega original do PR #11, já integrada à Sprint 4. MongoDB recebe texto e JSON sanitizados com tenant/nota/despesa; referência determinística e primeira gravação canônica impedem duplicação em retry. PostgreSQL vincula `Receipt.mongo_ref_id` e aplica valor/categoria confiáveis numa transação. Campos insuficientes preservam a entrada manual e marcam revisar. Leituras autenticadas expõem somente extração estruturada. A data extraída é uma sugestão; aplicação automática não foi acordada.

Arquivos centrais: `app/modules/expenses/ocr.py`, `app/db/mongo/collections.py`, `app/presentation/http/trips.py`, `trip_schemas.py`, `tests/test_s5_03_ocr_persistence.py`.

### S5-04 — Correção manual

Integrada a entrega existente do PR #18, sem descartar autoria/histórico. O adaptador consome a saída real da S5-02, com limite configurável inclusivo [0,1] e respeito à decisão de revisão do extrator. `PATCH /expenses/{expense_id}/ocr` valida valor decimal positivo, categoria ativa no tenant e data compatível. Somente dono colaborador ou Admin do tenant. Exige despesa revisar e viagem aberta. Registra autor, horário, antes/depois na tabela de auditoria com RLS. Bloqueios de linha protegem contra duas correções simultâneas e chegada tardia do OCR.

Migration: `n5d41f87b2c6`. Adicionada configuração reproduzível `CREDLY_OCR_CONFIDENCE_THRESHOLD=0.85` ao `.env.example`. Documentação antiga da S5-03 atualizada para refletir a integração da Mariana. A reavaliação da política pertence ao PR da Onda 2; esta onda invalida o resultado antigo quando os dados mudam.

## Critérios

| Critério | Evidência | Status |
| --- | --- | --- |
| Texto/JSON Mongo por tenant e vínculo SQL | Persistência/releitura reais, documento sanitizado, rejeição de referência fora do escopo | Verificado |
| Valor/categoria/status validado ou revisar | Casos de confiança, categoria inválida, edição e retry | Verificado |
| Swagger público | Exemplos pendente, validado, revisar; testes de OpenAPI | Verificado |
| Correção dos três campos por dono/Admin | Testes HTTP com JWT, payload inválido, outro colaborador e tenant | Verificado |
| Autor, horário e atomicidade | Releitura de auditoria SQL; rollback simulado e correções concorrentes | Verificado |
| Persistência entre dois bancos | Falha Mongo, rollback SQL após Mongo, replay canônico e concorrência | Verificado |
| Pipeline real Tesseract → LLM → persistência | Worker S5-01 ainda usa armazenamento em memória | Integração externa pendente |
| Correção após encerramento/aprovação | Mantida restrição existente; transição precisa de alinhamento com S5-07/S5-08 | Dependência de contrato |

## Verificações executadas nesta revisão

Em containers próprios efêmeros, sem usar nem alterar bases compartilhadas: PostgreSQL 16, MongoDB 7, Redis 7; fixtures sintéticas e JWT de teste.

- `uv sync --locked`: passou.
- `uv run --no-sync alembic upgrade head`: passou.
- `uv run --no-sync python -m app.db.seed`: passou no banco de teste.
- `S503_REAL_DATABASES=1 uv run --no-sync pytest -q --tb=short`: **222 aprovados**, um aviso de depreciação Starlette/AnyIO.
- `uv run --no-sync alembic downgrade m4c29d63e0f7` e novo upgrade: passaram.
- `git diff --check`: passou.

Uma execução inicial pela chamada direta `.venv/bin/pytest` teve 221 aprovados e uma falha: subprocesso do teste não achou `alembic` no PATH. Corrigida a invocação para `uv run`; a suíte completa acima passou sem alterar o teste.

## Limitações e validação manual

- Solicitar a Lucas ligação do worker ao adaptador documentado. A saída sintética passa pelo extrator real S5-02; não foi usada chamada real ao modelo nem foto real.
- Homologar com Andreia S5-05 os estados, sugestão e correção na API publicada.
- Definir com S5-07/S5-08 a correção depois do encerramento, antes de ampliar permissões.
- CI remoto e links serão registrados no PR após publicação. Bancos reais locais não equivalem a deploy ou aceite do cliente.

Auditoria completa das referências e limites: [auditoria-2026-11-17.md](auditoria-2026-11-17.md).
