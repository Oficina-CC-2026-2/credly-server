# S5-11 | Leitura do QR code da NFC-e antes do OCR

Base de trabalho `merge-Sprint-4` em `8c26842068272ee02f56fcb4a0c562a22c3dd484`. Nota com QR code tem os dados lidos do portal da SEFAZ; sem QR code, segue para o OCR. A história entrega a leitura do QR code, a consulta à SEFAZ dos 27 estados e o desvio para o OCR. A chamada dentro do worker (S5-01) e a gravação da origem no MongoDB (S5-03) dependem dessas histórias chegarem à base e estão descritas abaixo.

## Estrutura

O código segue as camadas descritas no README. Nenhum arquivo existente da aplicação foi alterado.

```text
app/domain/nfce/          # chave de acesso, QR code e dados da nota
app/application/nfce/     # caso de uso ExtractInvoice e suas portas
app/infrastructure/nfce/  # OpenCV, cliente HTTP restrito e portais das SEFAZ
```

## Interface interna para S5-01

O ponto de integração é `create_extract_invoice`, em `app/infrastructure/nfce/extract_invoice_factory.py`. Ele recebe o OCR como função `Callable[[bytes], object]`, o mesmo formato de `extract_text` e de `_custom_extractor` em `app/modules/ocr/worker.py`. O caso de uso é síncrono, como a task Celery. Crie-o uma vez por processo: a criação prepara os 27 portais e leva cerca de 0,2 s.

Em `app/modules/ocr/worker.py`:

```python
from app.application.nfce import ExtractionSource
from app.infrastructure.nfce.extract_invoice_factory import create_extract_invoice


def _run_ocr(image_bytes: bytes) -> str:
    """OCR usado quando a nota não tem QR code utilizável."""
    if _custom_extractor is not None:
        return _custom_extractor(image_bytes)
    return extract_text(image_bytes)


_extract_invoice = create_extract_invoice(_run_ocr)
```

Dentro do `try` de `process_receipt_ocr`, o trecho que hoje escolhe entre `_custom_extractor` e `extract_text` passa a ser:

```python
image_bytes = storage.download_receipt(tenant_id, object_key)
extraction = _extract_invoice.execute(image_bytes)

if extraction.source == ExtractionSource.QR_CODE:
    extracted_text = ""  # o Tesseract não rodou; os dados estão em extraction.invoice
else:
    extracted_text = extraction.ocr_result
```

O restante da task continua igual. `_run_ocr` lê `_custom_extractor` a cada chamada, então `configure_ocr_worker(extractor=...)` dos testes da S5-01 continua valendo.

O OCR roda no máximo uma vez por chamada. Qualquer falha no caminho do QR code vira desvio para o OCR, e a exceção do próprio OCR não é capturada, então o retry do worker continua igual. Cada nova tentativa do worker repete a consulta à SEFAZ, que leva no máximo 15 s.

| Campo de `InvoiceExtraction` | Significado |
| --- | --- |
| `source` | `qrcode` quando os dados vieram da SEFAZ, `ocr` quando vieram do OCR. |
| `invoice` | Dados da nota (`ConsumerInvoice`) quando `source` é `qrcode`. |
| `ocr_result` | Retorno da função de OCR quando `source` é `ocr`. |
| `fallback_reason` | Motivo do desvio para o OCR. |
| `access_key`, `state` | Chave de acesso e UF, quando o QR code era válido. |

| `fallback_reason` | Quando ocorre |
| --- | --- |
| `qr_code_not_found` | Nenhum QR code na foto, ou arquivo que não é foto JPEG/PNG (PDF incluído) ou é grande demais. |
| `invalid_qr_code` | QR code que não é de NFC-e (modelo 65) ou com chave inválida. |
| `state_not_covered` | UF da chave sem portal configurado. |
| `sefaz_unavailable` | Portal fora do ar, lento, com erro HTTP ou redirecionamento não permitido. |
| `invoice_not_found` | Portal informou que a nota não existe. |
| `unexpected_page_layout` | Página fora dos formatos conhecidos ou com dados que não conferem. |
| `unexpected_error` | Qualquer outra falha no caminho do QR code. |

`ConsumerInvoice` traz chave de acesso, UF, número, série, data de emissão, CNPJ e nome do emitente, itens (descrição, código, quantidade, unidade, preço unitário e total), total da nota e formas de pagamento. Dados do consumidor, como CPF, não são lidos da página. Notas enviadas em PDF sempre seguem para o OCR.

## Integração com S5-03

`suggested_expense_fields(invoice)`, em `app/application/nfce`, converte a nota nos campos de `OcrExtraction`:

| Campo | Valor |
| --- | --- |
| `amount` | Total da nota; `None` quando não há valor a pagar. |
| `expense_date` | Data de emissão; `None` quando a data da página não confere com o mês da chave de acesso. |
| `confidence` | `1`, porque os dados passaram pelas conferências abaixo. |
| `category_id` | `None`: a nota não informa categoria. |

Exemplo para o caminho do QR code:

```python
from app.application.nfce import suggested_expense_fields
from app.modules.expenses.ocr import ReceiptOcrResult

result = ReceiptOcrResult.model_validate({
    "tenant_id": tenant_id,
    "receipt_id": receipt_id,
    "object_key": object_key,
    "ocr_text": "",
    "llm_response": {
        "source": "qrcode",
        "access_key": extraction.access_key,
        "state": extraction.state,
    },
    "extraction": suggested_expense_fields(extraction.invoice),
})
```

O critério pede a origem do dado no MongoDB. `ReceiptOcrResult` não tem campo para isso (`extra="forbid"`). Há duas opções a alinhar com o responsável pela S5-03: gravar `source` dentro de `llm_response`, como no exemplo, que já funciona hoje porque esse campo não tem esquema fixo; ou incluir `source` (`qrcode` ou `ocr`) como campo próprio do resultado e do documento de `receipt_ocr_results`.

Como `category_id` é `None`, o `persist_receipt_ocr` atual marca a despesa como `revisar` mesmo com confiança `1`. Para uma nota lida na SEFAZ chegar a `validado`, a categoria precisa vir de outra fonte, como a sugestão da S5-02.

## Estados

Os 27 estados são consultados no endereço oficial de QR code publicado pelo ENCAT (lista mantida pela biblioteca sped-nfe em `storage/wsnfe_4.00_mod65.xml`, novembro de 2026), em `app/infrastructure/nfce/state_portals.py`. Cada estado só acessa hosts do próprio domínio de governo (`*.uf.gov.br`). O DF usa `https://ww1.receita.fazenda.df.gov.br/DecVisualizador/Nfce/qrcode`, destino do endereço publicado.

A página é lida em dois formatos: o padrão da maioria das SEFAZ (`(Código: X) Qtde.: … Vl. Unit.: … Vl. Total`) e a tabela DANFE (`Código Descrição Qtde Un Vl Unit Vl Total`). Nenhum portal pôde ser acessado durante o desenvolvimento; os formatos foram conferidos em consultas públicas impressas de NFC-e reais.

| Situação | Estados |
| --- | --- |
| Formato padrão conferido em consultas reais | AL, BA, DF, MS, PR, SC, SP |
| Formato padrão e tabela DANFE conferidos | RS |
| Página do QR code carregada por JavaScript; tende a seguir para o OCR | CE |
| Sistema com formato próprio; tende a seguir para o OCR | MG |
| Endereço oficial configurado, formato ainda não conferido | AC, AM, AP, ES, GO, MA, MT, PA, PB, PE, PI, RJ, RN, RO, RR, SE, TO |

Um estado cuja página não esteja nesses formatos não quebra nada: a nota segue para o OCR com `unexpected_page_layout`. Se um estado mudar de endereço, atualize `STATE_PORTAL_ADDRESSES`.

## Segurança e conferências

- A consulta sempre usa o endereço oficial do estado com apenas o parâmetro `p` do QR code. O endereço escrito no QR code nunca é acessado.
- O cliente HTTP só segue redirecionamentos para hosts do estado, nunca volta de HTTPS para HTTP e limita o tempo total (15 s) e o tamanho da resposta (1 MB). Os portais que respondem em HTTPS com certificado verificável são consultados por `https://` (AL, ES, MT, PB, PE, PI, PR, RO, além dos que já eram). Oito ainda saem por `http://` (lista `HTTP_ONLY_STATES` em `state_portals.py`): AC e SE (certificado autoassinado), CE (autoassinado na cadeia), BA e MA (cadeia incompleta), RN (certificado de outro host), MS e TO (o HTTPS redireciona de volta para `http://`, que o cliente recusa). Nesses estados o tráfego não tem TLS: a consulta leva só o parâmetro `p` do QR code, mas a página (e o total da nota) poderia ser alterada no caminho; o valor lido da SEFAZ continua sendo conferido com o declarado pelo antifraude. Verificado em 09/12/2026 a partir de um container Debian com o próprio cliente seguro do app; reverifique quando um estado corrigir o certificado.
- O parâmetro `p` não aparece nos logs.
- Só fotos JPEG ou PNG de até 20 MB e 50 megapixels são decodificadas. As demais seguem direto para o OCR.
- Os dados da página só são aceitos quando conferem com o QR code e entre si: chave de acesso e CNPJ do emitente iguais aos da chave; cada item com quantidade × preço unitário igual ao total do item e total maior que zero; soma dos itens igual ao total publicado; quantidade de itens coerente. Uma data de emissão fora do mês da chave de acesso é descartada.
- Os totais são lidos só da parte gerada pela SEFAZ, entre o último item e a forma de pagamento, e cada um precisa aparecer uma única vez ali. Textos escritos pelo comerciante (descrições e informações complementares) não alteram os valores aceitos. Qualquer divergência segue para o OCR.

## Dependências

`opencv-python-headless` (leitura do QR code) e `numpy`, sem pacotes de sistema no Docker. Não conflitam com Pillow e pytesseract da S5-01. Depois de alterar o `pyproject.toml`, rode `uv lock` e versione o `uv.lock`.

## Como verificar

```bash
uv lock
uv sync --locked
uv run --no-sync pytest -q tests/test_architecture.py tests/test_s5_11_*.py
```

Os testes não acessam a internet. As consultas usam páginas de exemplo, um servidor HTTP local e um certificado autoassinado de teste em `tests/fixtures/s5_11/`.

## Evidências desta entrega

| Critério | Evidência | Status |
| --- | --- | --- |
| Nota com QR code lida no portal da SEFAZ, sem OCR | `tests/test_s5_11_qr_code_before_ocr.py` gera foto com QR code real e confere total, CNPJ e URL consultada. | Verificado |
| Sem QR code, segue para o OCR | Mesmo arquivo e `tests/test_s5_11_extract_invoice.py`, incluindo cada motivo de desvio. | Verificado |
| Todos os estados | 27 endereços em `test_s5_11_state_portals.py`; páginas de MS, PR, SC, SP e RS em `test_s5_11_other_states_pages.py`. | Verificado com páginas de exemplo |
| Chamada dentro do worker | Contrato acima, no formato de `extract_text`. A S5-01 ainda não está na base. | Integração pendente |
| Origem do dado no MongoDB | `extraction.source` disponível; campo em `ReceiptOcrResult` a alinhar com a S5-03. | Integração pendente |
| Portais reais | Sem acesso aos portais no desenvolvimento. Confirmar com NFC-e reais. | Pendente |
