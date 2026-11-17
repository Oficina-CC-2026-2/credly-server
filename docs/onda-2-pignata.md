# Onda 2 | S5-06 e S6-16

Data da verificação 13/11/2026.

## Bases e integração

A base do servidor é a S5-04, commit `4f9520d`, ainda no PR #18 para `merge-Sprint-4`. O PR desta onda fica empilhado sobre a branch da S5-04 para que seu diff contenha somente S5-06/S6-16. Depois do merge de #18, redirecionar o PR para `merge-Sprint-4`. O frontend usa `credly-web:merge-Sprint-4`, commit `241b3e5`, em worktree próprio. As alterações locais anteriores de Mobile no checkout original foram preservadas.

A revisão consultou também as branches `S5-01`, `Prototipo_Final`, PRs de aprovação, homologação e painel. O protótipo contém entregas adicionais, mas não substitui a base de integração acordada. O worker da S5-01 ainda guarda seu resultado em memória. A validação ponta a ponta via Celery/Tesseract/LLM permanece com essa integração, já documentada na S5-04. Os testes desta onda chamam a extração e a persistência com resposta sintética do LLM.

## S5-06

`revalidate_expense` usa o motor `evaluate()` da S3-12 e a versão de política aplicável à data final da despesa pelo repositório de políticas existente. Exclui a própria despesa das demais despesas da viagem. Usa categoria, data, valor decimal e situação do comprovante persistidos. É chamado tanto na aplicação confiável do OCR como na correção manual, antes do commit SQL.

Se não houver política para a data, a operação falha com conflito 409. Não confirma dados novos com resultado de política desatualizado. Falha de avaliação reverte os dados SQL e permite retry da persistência Mongo. Uma extração sem confiança suficiente mantém os dados atuais e o resultado anterior enquanto aguarda revisão. O comportamento de criação e edição comum da Sprint 4 continua no helper existente.

| Critério | Evidência | Situação |
| --- | --- | --- |
| Reavaliar após aplicação do OCR | Teste com persistência real e motor real, incluindo violação. | Verificado |
| Reavaliar após correção manual | Teste HTTP de correção que altera categoria e remove motivos anteriores. | Verificado |
| Atualizar status e motivos juntos | Mesmo commit da despesa, incluindo rollback sem política. | Verificado |
| Limite diário e teto de viagem | Teste detecta contagem duplicada da própria despesa. | Verificado |
| Versão pela data e retry seguro | Duas versões de política, correção de data e reentrega testadas. | Verificado |
| Execução iniciada pela foto no app | Depende de integrar o worker à extração/persistência. | Pendente |

## S6-16

`GET /super-admin/dashboard` exige token `super_admin` e devolve apenas agregados. A consulta global usa o mecanismo explícito de RLS do projeto. A migration `o6f52a98c3d7` permite leitura global de viagens e notas somente quando esse contexto é ativado por consulta, sem conceder escrita global.

As definições abaixo foram escolhidas para tornar o aceite concreto e estão expostas no contrato e na tela.

- `active_tenants` conta empresas com status `ativo` no momento da consulta.
- `failed_receipts` conta uma vez cada nota atualmente em `falhou` ou `erro`, considerando todo o histórico. A consulta aceita `erro` quando a migration da S5-01 estiver integrada.
- `trips_by_month` contém seis competências, incluindo a atual em UTC, pela data de início da viagem. Meses vazios têm zero. Essa série inclui todos os estados de viagem.
- `generated_at` informa a data/hora UTC da consulta.

A UI fica em `/app/super-admin/dashboard`, com links na área inicial e na navegação de tenants, indicadores e tabela mensal acessível. Distingue carregamento, zero, falha de rede/contrato e tentativa de recuperação. A autorização é aplicada no servidor e na rota Web. O serviço usa o ApiClient autenticado já existente. Os DTOs Web representam o contrato documentado deste endpoint e são escritos manualmente.

| Critério | Evidência | Situação |
| --- | --- | --- |
| Tenants ativos, viagens mensais e falhas em uma tela | UI e endpoint agregado. | Implementado/testado |
| Acesso exclusivo de Super Admin | JWT e bloqueio de outros papéis na API, testes de rota direta no Web. | Verificado |
| Dados de mais de um tenant | PostgreSQL com role api_user, agregação global e consulta seguinte restrita ao tenant. | Verificado |
| Estados de erro, vazio e retry | Testes da UI e contrato inválido. | Verificado |
| Validação visual no ambiente publicado | Não foi executada nesta entrega. | Pendente |

## Verificações

- `uv sync --locked` em ambiente temporário, migrations e seed sintético passaram.
- `S503_REAL_DATABASES=1 pytest -q --tb=short` passou com **211 testes**, PostgreSQL 16, MongoDB 7 e Redis efêmeros. Testes de HTTP usam JWT sintético.
- Downgrade da migration nova até S5-04 e novo upgrade passaram.
- Web passou em instalação limpa, lint, typecheck, **87 testes** e build Vite.
- O lint Web encontrou um parâmetro Mobile já sem uso na base. Foi removido somente o argumento do callback.
- A instalação Web reportou 17 avisos de dependências, 13 moderados e 4 altos. O lockfile da base foi preservado.
- As primeiras chamadas a bancos foram bloqueadas pelo sandbox. As verificações finais foram executadas com acesso aprovado às instâncias efêmeras.
- O GitHub recusou a publicação de alterações em workflows porque a credencial OAuth não tem escopo workflow. As alterações para incluir MongoDB e os destinos de integração foram preservadas no patch local output/credly/onda2-server-ci.patch, fora do repositório. O código e os testes foram publicados com o workflow original. A execução remota para esta base fica pendente da aplicação do patch por uma credencial autorizada.

O aceite manual de frontend conectado à API publicada, a integração do worker e o alinhamento das definições de métricas ficam no checklist do time. Nenhuma ação da Onda 3 foi iniciada.

## Atualização de 17/11/2026

A entrega foi reconciliada com `merge-Sprint-4` em `b22d897` e reorganizada para main, preservando as correções de segurança/LGPD. Consulte [o relatório atual](pignata/onda-2-relatorio.md) para os 229 testes reais, os novos casos de falha do motor e os limites de CI/homologação. Os resultados anteriores acima são históricos.
