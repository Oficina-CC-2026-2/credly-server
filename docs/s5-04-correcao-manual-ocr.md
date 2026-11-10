# S5-04 | Correção manual do OCR

Base `merge-Sprint-4` em `e414fd4546dd875f240871beada3ea27ea50b33d`. A S5-02/S6-04 entrou pelo [PR #17](https://github.com/Oficina-CC-2026-2/credly-server/pull/17) e a S5-03 pelo [PR #11](https://github.com/Oficina-CC-2026-2/credly-server/pull/11).

## Do resultado do OCR à revisão

`persist_extracted_receipt_ocr`, em `app/modules/expenses/ocr.py`, recebe o `OcrExtractionResult` da S5-02 e o contexto da nota obtido pelo worker. Ele preserva texto e JSON já sanitizados, converte o valor para decimal, valida o identificador de categoria e usa a persistência da S5-03. Categoria ausente, inválida, inativa ou de outro tenant mantém o valor digitado e encaminha a despesa para revisão.

Configure o limite com `CREDLY_OCR_CONFIDENCE_THRESHOLD`. O padrão é `0.85` e a escala é de 0 a 1. Use o mesmo limite ao instanciar o extrator e ao persistir. Uma confiança abaixo do limite ou uma decisão de revisão do extrator mantém os dados digitados e coloca a despesa em `revisar`. Alertas críticos do extrator podem exigir revisão mesmo acima do limite. A decisão é guardada no documento MongoDB e reaproveitada no retry. `Receipt.ocr_status` continua representando o processamento e `Expense.status` representa a validação dos dados.

## Contrato para S5-05

`PATCH /expenses/{expense_id}/ocr` recebe os três valores finais, mesmo quando só um deles mudou.

```json
{
  "amount": "148.90",
  "category_id": "30000000-0000-0000-0000-000000000001",
  "expense_date": "2026-11-08"
}
```

- **200.** Despesa em `revisar` passa para `validado`. O valor precisa ser positivo e ter até duas casas decimais, a categoria deve estar ativa no tenant e a data deve ser igual ou posterior ao início da viagem.
- **401/403/404.** Somente colaborador dono da viagem ou Admin do mesmo tenant pode corrigir. O servidor obtém o autor e o tenant do token.
- **409.** A viagem precisa estar aberta e a despesa ainda precisa estar em revisão. Duas correções simultâneas gravam uma única alteração.
- **422.** Corpo inválido ou valor, data ou categoria fora do contrato.

O PostgreSQL grava a alteração e o evento `expense_ocr_correction` na mesma transação. O evento guarda autor, horário e valores antes/depois com isolamento por tenant. Os eventos acompanham o ciclo de vida da despesa. O documento original do OCR permanece ligado à nota e o `GET /expenses/{expense_id}/ocr` distingue os valores atuais da sugestão extraída.

A edição mantém a regra atual de viagem aberta. O PR da S5-07 propõe impedir o encerramento enquanto houver despesa em revisão. A correção após encerramento ou durante aprovação precisa de decisão com S5-07/S5-08. Quando os dados mudam, o resultado de política anterior é invalidado. O novo cálculo pertence à S5-06.

## Integração e validação

O código da S5-01 está na branch `S5-01`. Nessa revisão, o worker do Lucas salva o texto em memória e grava uma referência que não aponta para a coleção da S5-03. Para homologar o pipeline, o worker precisa passar o texto ao extrator e entregar seu resultado a `persist_extracted_receipt_ocr` em vez de gravar essa referência. A integração precisa ser combinada com Lucas. A chamada final ao Tesseract/LLM e o fluxo Mobile da S5-05 são verificados nas integrações respectivas.

Para executar as verificações em instâncias efêmeras com PostgreSQL, MongoDB e Redis:

```bash
uv sync --locked
uv run --no-sync alembic upgrade head
uv run --no-sync python -m app.db.seed
S503_REAL_DATABASES=1 uv run --no-sync pytest -q --tb=short
```

A opção `S503_REAL_DATABASES=1` ativa os testes de persistência e correção com os bancos reais, incluindo concorrência e RLS. A resposta do LLM é sintética e passa pelo extrator real da S5-02.

| Verificação | Resultado |
| --- | --- |
| Base combinada S5-02/S5-03, antes da implementação | 197 testes aprovados, com PostgreSQL e MongoDB efêmeros. |
| Limite configurável e alerta crítico acima do limite | Verificados com a extração da S5-02 e a persistência da S5-03. |
| Correção, autorização, RLS, concorrência e rollback | Verificados com JWT de teste, PostgreSQL e MongoDB. |
| Migration `n5d41f87b2c6` | Upgrade, downgrade para a revisão anterior e novo upgrade aprovados. |
| Suíte final `S503_REAL_DATABASES=1 pytest -q --tb=short` | 206 testes aprovados. |
| Fluxo real Celery → OCR → LLM → persistência | Pendente da integração com a S5-01. |
