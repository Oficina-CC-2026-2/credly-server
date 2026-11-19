# S5-03 | Persistência do resultado do OCR

Base de trabalho `merge-Sprint-4` em `8c26842068272ee02f56fcb4a0c562a22c3dd484`. A história implementa a persistência e a leitura do resultado. O worker, a extração via LLM, a correção manual e a reavaliação de política pertencem a entregas separadas.

## Interface interna para S5-01 e S5-02

O ponto de integração é a função assíncrona `persist_receipt_ocr`, em `app/modules/expenses/ocr.py`. O worker deve montar `ReceiptOcrResult` com `tenant_id`, `receipt_id`, a `object_key` que efetivamente leu, `ocr_text`, `llm_response` (objeto JSON) e `extraction` (campos normalizados). A despesa é localizada pelo vínculo SQL da nota. Não aceite esses identificadores como autorização a partir de dados extraídos do documento.

```python
from decimal import Decimal

from app.modules.expenses.ocr import ReceiptOcrResult, persist_receipt_ocr

result = ReceiptOcrResult.model_validate({
    "tenant_id": receipt_tenant_id,
    "receipt_id": receipt_id,
    "object_key": processed_object_key,
    "ocr_text": extracted_text,
    "llm_response": parsed_llm_response,
    "extraction": {
        "amount": "80.99",
        "category_id": suggested_category_id,
        "expense_date": "2026-11-07",
        "confidence": "0.92",
    },
})
outcome = await persist_receipt_ocr(result, minimum_confidence=Decimal("0.90"))
```

O exemplo usa escala de confiança de 0 a 1 e limite ilustrativo. A escala, o significado da confiança e a origem do limite precisam ser alinhados com a S5-02/S5-04. Não há valor padrão de negócio nesta entrega. Para campos não extraídos ou inválidos, o adaptador deve enviar `null`; dinheiro válido usa decimal positivo com até duas casas. A data extraída é sugestão, e a categoria só é disponibilizada quando pertence ao tenant e está ativa no momento da primeira gravação. Em processo assíncrono, mantenha o mesmo event loop para os pools ou injete sessões/coleção com ciclo de vida controlado pelo worker. A aplicação HTTP não oferece rota de ingestão do resultado bruto.

| Retorno | Significado |
| --- | --- |
| `persisted` | Resultado vinculado à nota e transação SQL confirmada. |
| `already_persisted` | A nota atual já tem referência. Nenhum dado da despesa é reaplicado. |
| `ignored` | A nota não existe no escopo informado, a chave não é mais a atual ou o OCR já está em estado que não aceita o resultado. |

Trate indisponibilidade de MongoDB e falhas transacionais SQL como falhas do processamento. O serviço deixa o estado SQL sem alterações quando a transação falha e permite nova tentativa. O worker deve evitar regredir estados terminais quando receber uma reentrega.

## Persistência e estados

- `receipt_ocr_results` guarda o texto, o JSON do LLM, a extração normalizada, o limiar usado e os vínculos com tenant, despesa e nota. Antes de armazenar o conteúdo bruto, o serviço oculta padrões de CPF em texto/JSON e o conteúdo do campo `cpf`. A política ampla de sanitização e retenção permanece com a S6-04.
- A referência é determinística por tenant, nota e chave do objeto. O primeiro resultado gravado para essa identidade é mantido. Se o MongoDB gravar e o SQL falhar, a reentrega encontra o mesmo documento e usa os campos e o limiar da primeira gravação. Uma edição entre a gravação Mongo e a nova tentativa conserva valor, categoria e data atuais e encaminha o resultado para revisão. O vínculo e a atualização da despesa são confirmados juntos no PostgreSQL. A coleção usa o índice único padrão de `_id`.
- OCR concluído coloca a nota em `concluido`. Se a despesa ainda está `registrada`, a viagem está aberta e valor, categoria e confiança são utilizáveis, aplica valor e categoria e marca `validado`. Dados insuficientes ou chegada após o encerramento mantêm os valores atuais e marcam `revisar`. Uma despesa que já saiu de `registrada` não recebe nova aplicação automática. A data existente e os campos de política são preservados.
- Substituir a nota por outra chave na edição existente remove o vínculo anterior da nota e volta o OCR a `pendente`. Uma entrega com a chave anterior é ignorada. O protocolo pressupõe que a chave identifica conteúdo imutável depois de vinculada. Sobrescrever o objeto mantendo a mesma chave, reaproveitar uma chave antiga ou exigir múltiplas versões do resultado para uma mesma chave precisa de um identificador de versão acordado com a S5-01.
- Os campos SQL necessários já existem. Não há migration nova nem revisão das decisões de política da Sprint 4.

## Contrato HTTP para S5-05

`GET /expenses/{expense_id}/ocr` usa o token do colaborador dono da viagem ou do Admin do tenant. O Swagger inclui exemplos para resultado validado, revisão e resultado pendente. A resposta traz os dados atualmente persistidos na raiz e `extraction` com `amount`, `category_id`, `expense_date` e `confidence` sugeridos pelo OCR. `extraction` é `null` quando não há resultado vinculado. `ocr_status` é `null` quando não há nota. Dinheiro e confiança são strings decimais na resposta JSON. O retorno não contém texto bruto, JSON bruto, chaves de storage ou identificador do documento Mongo.

| Código | Quando ocorre |
| --- | --- |
| 200 | Despesa autorizada, com ou sem resultado do OCR. |
| 401 | Sem autenticação válida. |
| 403 | Perfil sem acesso ou sem tenant. |
| 404 | Despesa ausente ou fora do escopo do usuário. |
| 503 | Resultado vinculado indisponível, fora do escopo Mongo ou inválido. |

## Como verificar

```bash
uv sync --locked
uv run --no-sync pytest -q tests/test_s5_03_ocr_persistence.py
uv run --no-sync pytest -q tests/test_s4_09_trip_expense_openapi.py tests/test_s4_trips_expenses_integration.py
```

Com PostgreSQL e MongoDB **efêmeros**, configure as URLs de teste para instâncias isoladas e aplique as migrations da base. A suíte usa dados sintéticos, configura o tenant pelas sessões reais e cria uma coleção exclusiva por caso.

```bash
uv run --no-sync alembic upgrade head
S503_REAL_DATABASES=1 uv run --no-sync pytest -q tests/test_s5_03_ocr_persistence.py
```

Sem a opção de bancos reais, usa SQLite e um substituto do adaptador Mongo. O teste de concorrência é executado apenas no modo de bancos reais. Os testes HTTP usam JWT assinado com segredo sintético para exercitar a validação do token e a autorização por recurso. O pipeline real com S5-01/S5-02 e os consumidores S5-05/S5-06 ainda dependem da integração das respectivas histórias.

## Evidências desta entrega

| Critério | Evidência | Status |
| --- | --- | --- |
| Persistir conteúdo do OCR e do LLM em MongoDB com tenant e vincular `Receipt.mongo_ref_id` | Testes com MongoDB 7 e PostgreSQL 16 efêmeros conferem documento, vínculo, ocultação de CPF e isolamento. | Verificado |
| Atualizar valor, categoria e status com extração confiável | Suíte cobre limiar, dados incompletos, viagem encerrada e edição durante retry. | Verificado |
| Publicar contrato de leitura no Swagger | OpenAPI validado na suíte. Endpoint testado com JWT sintético de dono, Admin, outros perfis e outro tenant. | Verificado |
| Consumir a saída real do worker e do extrator | Em 17/11, S5-02 está integrada pelo PR #17 e seu contrato é consumido pelo adaptador da S5-04. S5-01 em `80af54c` ainda grava referência em memória e precisa chamar esse adaptador. | Implementado com integração pendente |
| Publicar PR na base de integração | Entrega reorganizada para `main`, conforme instrução de 17/11. A base inclui `merge-Sprint-4` em `b22d897`, necessária para modelos, autenticação e políticas. | Preparado |

Em 10/11/2026, `uv sync --locked`, `alembic upgrade head`, seed sintético, compilação dos módulos alterados e `git diff --check` passaram. A execução final `S503_REAL_DATABASES=1 pytest -q --tb=short` passou com **187 testes**. Uma execução anterior encontrou falha intermitente no teste existente `test_audit_log_on_policy_edition`. A falha foi reproduzida na revisão base ao usar um UUID que o SQLite interpreta como notação numérica.
