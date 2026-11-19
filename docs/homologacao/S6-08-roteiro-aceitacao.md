# S6-08 · Roteiro de aceitação e sessão de homologação

Responsável: Andreia (condução) · Apoio técnico: Renato · Ambiente: homologação S6-07

Este roteiro é a base da sessão com o cliente. Cada caso tem os passos, o resultado esperado e um campo para o veredito. Os bugs registrados aqui entram direto no mutirão da S6-09 (Onda 4).

## 1. Objetivo e critério de aceite da sessão

- O cliente executa (ou acompanha) os fluxos principais do Credly no ambiente de homologação, com dados de demonstração e sem intervenção no banco.
- **Sessão aceita** quando todos os casos marcados **[Essencial]** passam ou têm só bugs **menores** registrados, e o cliente assina a ata (seção 8).
- Um bug **bloqueante** em caso essencial não reprova a sessão inteira. Ele entra na S6-09 e o caso é reexecutado no reteste final.

## 2. Papéis na sessão

| Papel | Quem | O que faz |
| --- | --- | --- |
| Condutora | Andreia | Segue o roteiro, controla o tempo e lê os resultados esperados em voz alta |
| Apoio técnico | Renato | Acompanha logs e `/api/health/ready` e responde dúvidas técnicas, sem mexer em dados durante a sessão |
| Registro | 1 pessoa do time (a definir) | Preenche veredito, evidência (print/hora) e bugs na hora |
| Cliente | Representante(s) | Executa os passos ou valida o que é mostrado na tela |

## 3. Preparação (D-1 e 1 h antes)

Checklist técnico. Se algum item falhar, a sessão não começa: avisar o cliente e remarcar.

| # | Item | Como conferir | Dono | OK |
| --- | --- | --- | --- | --- |
| P1 | Stack de homologação no ar | `GET https://HOMOLOG_DOMAIN/api/health/ready` → `200` com os 4 checks `ok` | Artur | ☐ |
| P2 | Migrations em dia | Serviço `migrate` concluído no último deploy | Artur | ☐ |
| P3 | Seed de demonstração aplicado | `run --rm seed` com `CREDLY_SEED_COMMAND="python -m app.db.seed_demo"`; painel mostra Aurora e Boreal com 6 meses de viagens | Renato | ☐ |
| P4 | Super Admin do seed base | Login `admin@credly.com` funciona (seed base `app.db.seed`) | Renato | ☐ |
| P5 | Worker de OCR + LLM ativos | Despesa de teste com foto sai de `pendente` para `validado`/`revisar` em menos de 1 min. **Sem isso, os casos M4–M6 não rodam** (a homologação sobe com OCR desligado por padrão) | Lucas / Mariana | ☐ |
| P6 | APK de homologação instalado | APK "Credly (Homolog)" do workflow do `credly-web`, instalado em 1 aparelho Android do time e, se houver, 1 do cliente | Artur | ☐ |
| P7 | Notas de teste à mão | 3 notas impressas: 1 NFC-e com QR code legível, 1 nota nítida sem QR, 1 nota borrada ou cortada (para cair em revisar) | Mariana | ☐ |
| P8 | Envio de e-mail | Caixa de teste recebendo os e-mails de aprovação/rejeição (S5-12) | Paracatu | ☐ |
| P9 | Senha da demo | Senha `CREDLY_SEED_DEMO_PASSWORD` passada ao cliente por canal privado, **nunca** neste documento nem nos slides | Andreia | ☐ |
| P10 | Viagem limpa para o fluxo ao vivo | O colaborador de demo tem **nenhuma** viagem aberta (para o caso M1 partir do zero) | Renato | ☐ |

### Contas usadas

Senha: a do ambiente, enviada em privado (P9). Todas as contas usam o domínio reservado `example.com`, sem dado pessoal real.

| Persona | Conta | Onde |
| --- | --- | --- |
| Colaborador | `colaborador@aurora.example.com` | App Android |
| Admin (aprovador) | `admin@aurora.example.com` | Painel web, `/login/admin-financeiro` |
| Financeiro | `financeiro1@aurora.example.com` | Painel web |
| Admin de outro tenant | `admin@boreal.example.com` | Painel web (prova de isolamento) |
| Super Admin | `admin@credly.com` | Painel web, `/login/superadmin` |

## 4. Agenda sugerida (≈ 90 min)

| Tempo | Bloco |
| --- | --- |
| 0–5 min | Abertura: objetivo, como registrar dúvidas, critério de aceite |
| 5–35 min | Bloco A: colaborador no app (M1–M7) |
| 35–60 min | Bloco B: aprovação no painel (W1–W6) |
| 60–75 min | Bloco C: gestão, dashboards e previsão (G1–G4) |
| 75–85 min | Bloco D: segurança, LGPD e acessibilidade (S1–S6) |
| 85–90 min | Leitura dos bugs registrados, classificação com o cliente e assinatura da ata |

## 5. Casos de teste

Veredito: **P** passou · **F** falhou (abrir bug) · **N/A** não executado (registrar o motivo).

### Bloco A: Colaborador no app (Android)

| ID | Caso | Passos | Resultado esperado | Histórias | Veredito |
| --- | --- | --- | --- | --- | --- |
| M1 | **[Essencial]** Login e abertura de viagem | Entrar com o colaborador → "Nova viagem" → cidade de origem + data de hoje → "Abrir viagem" | Viagem aparece na lista como **Aberta** | S1-09, S4-12 | ☐ |
| M2 | **[Essencial]** Despesa com NFC-e (QR code) | Na viagem → "Registrar despesa" → fotografar a nota com QR → enviar → categoria + valor → salvar | Resultado da política exibido (conforme/alerta/violação). Dados da nota lidos pelo portal da SEFAZ, sem passar pelo OCR | S4-11, S4-13, S5-11 | ☐ |
| M3 | **[Essencial]** Despesa com nota nítida (OCR) | Mesmo fluxo com a nota sem QR | Após salvar, o selo **Processando** aparece e muda sozinho para **Validado** em menos de 1 min | S5-01, S5-02, S5-03, S5-05 | ☐ |
| M4 | **[Essencial]** Nota ruim cai em revisão | Mesmo fluxo com a nota borrada; digitar um valor diferente do impresso | Selo muda para **Revisar**, com o botão "Conferir dados da nota" | S5-03, S5-04, S5-05 | ☐ |
| M5 | **[Essencial]** Correção manual | Tocar em "Conferir dados da nota" → comparar "Nota" × "Digitado" e a confiança → ajustar valor/categoria/data → "Confirmar dados" | Tela "Dados confirmados", selo **Validado** e aviso de que a política será reavaliada. No detalhe da viagem, o novo resultado de política aparece | S5-04, S5-05, S5-06 | ☐ |
| M6 | Regras da correção | Na correção, colocar data anterior ao início da viagem | Mensagem de data inválida; nada é salvo | S5-04, S5-05 | ☐ |
| M7 | **[Essencial]** Encerrar e enviar para aprovação | No detalhe → "Encerrar viagem" → confirmar | Viagem fica **Encerrada** (somente leitura), com resumo por categoria. Com despesa ainda em processando/revisar, o envio para aprovação é bloqueado | S4-15, S5-07 | ☐ |
| M8 | Registro offline | Ativar modo avião → registrar despesa → desativar | Despesa sincroniza sem duplicar | S4-14, S4-17 | ☐ |

### Bloco B: Aprovação no painel web (Admin)

| ID | Caso | Passos | Resultado esperado | Histórias | Veredito |
| --- | --- | --- | --- | --- | --- |
| W1 | **[Essencial]** Kanban de aprovação | Login como Admin → `/app/admin/aprovacoes` | 4 colunas. A viagem do M7 aparece em "aguardando aprovação" | S5-09 | ☐ |
| W2 | **[Essencial]** Detalhe da viagem | Abrir a viagem do M7 | Despesas, dados extraídos, alertas de política e imagem da nota (URL pré-assinada) | S5-10 | ☐ |
| W3 | **[Essencial]** Rejeitar com motivo | Rejeitar uma despesa sem motivo, depois com motivo | Sem motivo: bloqueado. Com motivo: rejeição registrada | S5-08 | ☐ |
| W4 | **[Essencial]** Aprovar viagem | Aprovar a viagem do M7 | Card muda de coluna. Colaborador recebe notificação in-app e e-mail | S5-08, S5-12 | ☐ |
| W5 | Aprovação em lote | Selecionar várias viagens conformes do seed → aprovar de uma vez | Todas mudam de coluna. Viagens não conformes não podem ser selecionadas | S5-14 | ☐ |
| W6 | Trilha de auditoria | Conferir o histórico da decisão do W4 | Quem decidiu, quando, estado anterior e posterior | S5-08 | ☐ |

### Bloco C: Gestão e análise

| ID | Caso | Passos | Resultado esperado | Histórias | Veredito |
| --- | --- | --- | --- | --- | --- |
| G1 | **[Essencial]** Dashboard do gestor | `/app/admin/dashboard` | Gastos por categoria/mês dos 6 meses do seed, viagens aguardando e tempo médio de aprovação | S6-06 | ☐ |
| G2 | Previsão de gastos | No dashboard, ver a previsão | Gráfico com a projeção (média móvel ponderada) a partir do histórico | S6-13 | ☐ |
| G3 | Resumo por categoria | Conferir o e-mail/notificação de resumo | Totais por categoria batem com o detalhe da viagem | S5-15 | ☐ |
| G4 | Dashboard do Super Admin | Login como Super Admin → `/app/super-admin/dashboard` | Tenants ativos, notas com falha e viagens por mês (6 meses), sem dados pessoais | S6-16 | ☐ |

### Bloco D: Segurança, LGPD e acessibilidade

| ID | Caso | Passos | Resultado esperado | Histórias | Veredito |
| --- | --- | --- | --- | --- | --- |
| S1 | **[Essencial]** Isolamento entre empresas | Login como `admin@boreal.example.com` → procurar a viagem do M7 (Aurora) | Não aparece em lista, Kanban nem dashboard | S1-06, S1-07, S6-02 | ☐ |
| S2 | **[Essencial]** Limite de tentativas no login | Errar a senha várias vezes seguidas | Após o limite, mensagem "Muitas tentativas" (429); a conta certa volta a entrar depois da janela | S6-01 | ☐ |
| S3 | Upload só de imagem | (Apoio técnico) Tentar enviar um arquivo não imagem como nota | Rejeitado | S6-01 | ☐ |
| S4 | Mapa de dados LGPD | Apresentar `docs/lgpd/S6-03-mapa-de-dados.md` | Cliente entende quais dados são coletados, para quê, onde ficam e por quanto tempo | S6-03 | ☐ |
| S5 | CPF mascarado | (Apoio técnico) Mostrar o JSON do OCR / log de uma nota com CPF | CPF aparece mascarado | S6-04 | ☐ |
| S6 | Anonimização de desligado | Admin anonimiza um colaborador do seed | Nome/e-mail/CPF anonimizados; despesas e totais continuam no histórico | S6-15 | ☐ |
| S7 | Acessibilidade | Navegar Login, Kanban e Dashboard só pelo teclado; conferir foco visível e leitor de tela em 1 tela | Tudo alcançável por teclado, com rótulos lidos corretamente | S6-14 | ☐ |

## 6. Registro de bugs

Um bug por linha, preenchido na hora. Severidade combinada com o cliente no fechamento.

| Severidade | Critério |
| --- | --- |
| **Bloqueante** | Impede concluir um caso essencial, perde ou expõe dados, ou mistura tenants. Entra obrigatoriamente na S6-09 |
| **Maior** | O caso conclui, mas com resultado errado ou um contorno que o cliente não aceitaria em produção |
| **Menor** | Texto, layout ou usabilidade que não muda o resultado |

| # | Caso | Severidade | O que aconteceu (passos + esperado × obtido) | Evidência (print / horário / aparelho) | Issue S6-09 |
| --- | --- | --- | --- | --- | --- |
| B1 | | | | | |
| B2 | | | | | |
| B3 | | | | | |

Depois da sessão, cada bloqueante vira uma issue `S6-09 · <caso> · <resumo>` com o link deste registro. O horário ajuda o apoio técnico a achar o log correspondente.

## 7. Plano B durante a sessão

| Problema | O que fazer |
| --- | --- |
| OCR não sai de "Processando" | Seguir com M7 em diante usando uma viagem do seed. Marcar M3–M6 como F com bug bloqueante e reexecutar no reteste |
| App não conecta | Conferir `/api/health/ready`. Se a API está ok, testar o aparelho em outra rede. Os casos de painel seguem normalmente |
| E-mail não chega | Mostrar a notificação in-app e registrar o bug do e-mail |
| Ambiente fora do ar | Pausar 10 min para o apoio técnico. Sem solução, remarcar; **não** fazer a demo em ambiente local como substituto da homologação |

## 8. Ata da sessão

| Campo | Preencher |
| --- | --- |
| Data / horário | |
| Versão (commit da imagem `credly-server` e `credly-web`, APK) | |
| Participantes (cliente e time) | |
| Casos essenciais: passaram / total | |
| Bugs: bloqueantes / maiores / menores | |
| Decisão | ☐ Aceito ☐ Aceito com ressalvas (bloqueantes na S6-09 + reteste) ☐ Não aceito |
| Data do reteste final (S6-09) | |
| Assinatura do cliente | |
| Assinatura da condutora | |

## 9. Reteste final (S6-09)

1. Para cada issue S6-09 fechada, reexecutar o caso de origem e os casos essenciais do mesmo bloco.
2. Registrar o novo veredito na tabela da seção 5, com a data do reteste.
3. Atualizar a ata: decisão final e versão retestada.
