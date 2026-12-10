# Idempotência da fila offline

A fila offline do app reenvia uma operação quando a resposta se perde (rede caiu depois de o servidor gravar).
Sem proteção, cada reenvio criaria outra viagem, outra despesa ou outro objeto. As três operações que a fila
dispara aceitam uma **chave de idempotência** (`idempotency_key`, UUID): repetir a mesma chave não cria
nada de novo.

## Regra para o app

1. Gere a UUID (v4) **uma única vez por item pendente da fila**, na hora em que o item entra na fila, e
   grave-a junto do item (no armazenamento local, antes do primeiro envio).
2. Use **a mesma UUID em toda repetição** desse item: nova tentativa, volta da conexão, reinício do app,
   login de novo. Nunca gere uma chave nova para repetir; chave nova só para um item novo.
3. Uma UUID por item e por operação: a chave da viagem, a de cada despesa e a de cada nota são diferentes.
4. Qualquer formato de UUID é aceito (minúsculas, maiúsculas ou sem hífens são tratados como a mesma chave).
   Valor que não é UUID é `422`.

## O que o servidor responde

| Resposta | Significa | O app faz |
| :--- | :--- | :--- |
| `201` | Criou agora. | Marca o item como enviado e guarda o `id` devolvido. |
| `200` com `Idempotency-Replayed: true` | Já existia: é o resultado do envio anterior, não um novo. | Trata como sucesso e usa o corpo como se fosse o `201`. O corpo traz o **estado atual** (a viagem pode já ter sido encerrada ou decidida desde então): atualize o estado local com ele. |
| `409` | A chave já foi usada com **outros dados** (só em `POST /trips`). | Erro do app, não retentar igual. Ver abaixo. |
| `422` | Corpo inválido (chave que não é UUID, campo errado) ou, nas despesas, nota que não é deste colaborador. | Não retentar igual; corrigir. Ver abaixo. |
| `401` | Token expirado. | Renovar a sessão e repetir **com a mesma chave**. |
| Rede, timeout, `5xx` | Não se sabe se gravou. | Repetir **com a mesma chave** (com espera crescente). É seguro. |

O cabeçalho `Idempotency-Replayed` é exposto ao CORS. Dois envios simultâneos com a mesma chave também são
seguros: um recebe `201` e o outro `200` com a mesma viagem.

## Por operação

| Operação | Onde vai a chave | Escopo da chave | Repetição |
| :--- | :--- | :--- | :--- |
| `POST /trips` | `idempotency_key` no corpo (opcional) | por colaborador do tenant | `200` + `Idempotency-Replayed: true` + a viagem original. Sem chave, cada `POST` cria uma viagem. |
| `POST /trips/{id}/expenses` | `idempotency_key` no corpo (opcional) | por tenant | `200` + `Idempotency-Replayed: true` + a despesa original. O corpo não é comparado: devolve a já criada. |
| `POST /uploads/receipts` | `idempotency_key` no corpo (opcional) | por colaborador do tenant | Devolve a **mesma `object_key`** (e uma URL de envio nova). Não há `200`/`Idempotency-Replayed` aqui. |

**Viagem (`POST /trips`).** A mesma chave com `origin_city` ou `start_date` diferentes é `409`
(`"Chave de idempotência já usada com outros dados"`): a chave pertence à viagem que já foi aberta. Isso só
acontece se o app reaproveitou a chave para outra viagem ou editou os dados de um item cujo envio já foi
tentado. Não repita: gere a chave só no item novo e não altere os dados de um item depois da primeira tentativa
de envio. A chave é por colaborador: outro colaborador, ou outra empresa, com a mesma chave cria a própria
viagem e nunca recebe a de ninguém.

**Nota (`POST /uploads/receipts`).** A `object_key` devolvida pertence ao colaborador que a pediu (o servidor a
assina com o usuário do token). Regras:

- use **sempre a `object_key` devolvida**; não a monte no app nem a derive da `idempotency_key` (ela não é
  igual a ela);
- repetir o pedido com a mesma `idempotency_key` devolve a mesma `object_key`; reenviar o arquivo (`PUT`) para
  a URL nova é seguro, regrava o mesmo objeto;
- a `object_key` de outro colaborador é recusada em `POST /trips/{id}/expenses` com `422`, e `POST
  /uploads/receipts/confirm` a trata como inexistente (`404`);
- uma `object_key` emitida antes desta regra e ainda não vinculada a despesa também dá `422` ao registrar a
  despesa: peça a URL de novo (`POST /uploads/receipts` com a mesma `idempotency_key`), reenvie o arquivo e use
  a `object_key` nova. Notas já vinculadas continuam sendo lidas normalmente.

## Sequência típica de um item da fila (viagem, despesa e nota)

1. `trip_key = uuid()`; `POST /trips` com `idempotency_key: trip_key` até receber `201` ou `200`.
2. `receipt_key = uuid()`; `POST /uploads/receipts` com `idempotency_key: receipt_key`; guarde a `object_key`
   devolvida; `PUT` do arquivo na `upload_url`; `POST /uploads/receipts/confirm` com a `object_key`.
3. `expense_key = uuid()`; `POST /trips/{id}/expenses` com `idempotency_key: expense_key` e a `object_key`
   guardada, até receber `201` ou `200`.

Cada passo pode ser repetido quantas vezes for preciso com as mesmas chaves e `object_key`.
