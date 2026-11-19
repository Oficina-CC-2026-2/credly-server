# Guia do Usuário — Credly

Este guia foi elaborado para que **clientes, colaboradores, gestores e administradores** consigam utilizar todas as funcionalidades do sistema Credly de ponta a ponta, sem depender da equipe de desenvolvimento.

---

## 1. Contas Pré-configuradas para Testes Rápidos (Seed de Demonstração)

O sistema possui duas empresas fictícias configuradas com 6 meses de histórico de viagens, despesas e políticas reais: **Aurora Alimentos** e **Boreal Tecnologia**.

Todas as contas abaixo utilizam a senha padrão de demonstração:
> **Senha padrão:** `123456` (o valor de `CREDLY_SEED_PASSWORD` no `.env`, que o `.env.example` define como `123456` para desenvolvimento).

| Papel | E-mail | Onde Acessar | O que pode fazer |
| :--- | :--- | :--- | :--- |
| **Colaborador** | `colaborador@aurora.example.com` | App Mobile ou `/login/colaborador` | Criar viagens, registrar despesas, tirar foto de notas e enviar prestação de contas. |
| **Gestor / Admin** | `admin@aurora.example.com` | Web: `/login/admin-financeiro` | Aprovar/rejeitar viagens no Kanban, ver Dashboard de gastos e previsões e recalcular a previsão. |
| **Financeiro** | `financeiro1@aurora.example.com` | Web: `/login/admin-financeiro` | Somente leitura: consultar as viagens de toda a empresa e o Dashboard de gastos. Não aprova, não rejeita e não recalcula a previsão. |
| **Admin Outro Tenant** | `admin@boreal.example.com` | Web: `/login/admin-financeiro` | Teste de isolamento multi-tenant (não enxerga dados da Aurora). |
| **Super Admin** | `admin@credly.com` | Web: `/login/superadmin` | Visão global da plataforma, saúde dos serviços e status de tenants. |

---

## 2. Guia do Colaborador (Viagens e Prestação de Contas)

O colaborador realiza toda a sua jornada pelo aplicativo mobile ou pela área `/app/colaborador`.

```mermaid
flowchart LR
    A[1. Abrir Viagem] --> B[2. Registrar Despesas]
    B --> C[3. Foto / QR Code]
    C --> D[4. Leitura OCR]
    D --> E{Nota Conforme?}
    E -- Sim --> F[5. Encerrar Viagem]
    E -- Revisar --> G[Correção Manual] --> F
    F --> H[6. Submeter para Aprovação]
```

### Passo 1: Abrir uma nova viagem
1. Faça login com sua conta de colaborador.
2. Na tela inicial de viagens, toque em **"Nova Viagem"**.
3. Preencha a **Cidade de Origem** (ex: *Recife, PE*) e a **Data de Início**.
4. Toque em **"Abrir viagem"**. Sua viagem agora está com status **Aberta** e pronta para receber despesas.

### Passo 2: Registrar uma despesa durante a viagem
1. Toque na viagem aberta para visualizar seus detalhes.
2. Toque no botão **"Registrar despesa nesta viagem"**.
3. Você pode anexar o comprovante de duas formas:
   - **Tirar foto da Nota Fiscal impressa**: use a câmera ou galeria do aparelho.
   - **Ler QR Code da NFC-e**: aponte a câmera para o QR Code da nota fiscal de consumidor. O sistema consulta diretamente a SEFAZ para preencher dados fiscais autênticos.
4. Selecione a **Categoria** (ex: *Alimentação, Transporte, Hospedagem*), informe o **Valor em R$** e a **Data**.
5. Toque em **"Salvar despesa"**.

### Passo 3: Entendendo os Selos de Leitura da Nota (OCR)
Após salvar uma despesa com nota fiscal anexada:
- 🟡 **Processando**: O sistema está lendo o texto da imagem em segundo plano.
- 🟢 **Validado**: A leitura foi concluída com alta confiança e os dados batem com a nota.
- 🟠 **Revisar**: A imagem estava cortada, borrada ou o valor digitado difere do lido pelo OCR.

### Passo 4: Como fazer a Correção Manual de uma Nota
1. Se a nota estiver com o selo **Revisar**, toque no botão **"Conferir dados da nota"**.
2. A tela exibirá a imagem da nota fiscal lado a lado com os dados digitados e a sugestão do OCR.
3. Ajuste os campos necessários (Valor, Categoria ou Data).
4. Toque em **"Confirmar dados"**.
5. O status passará para **Validado** e as políticas da empresa serão reavaliadas instantaneamente.

### Passo 5: Encerrar e Submeter a Viagem
1. Ao final de todos os compromissos da viagem, confira a lista de despesas e os totais acumulados.
2. Toque em **"Encerrar viagem"** e confirme.
3. A viagem passará para o status **Aguardando Aprovação** (somente leitura) e entrará imediatamente na fila do seu gestor.
> *Nota: Não é permitido encerrar viagens caso existam despesas com leitura pendente de conferência.*

---

## 3. Guia do Gestor / Admin (Aprovações e Métricas)

O gestor acessa o painel web em `http://localhost:5173/login/admin-financeiro`.

### 3.1. Painel Kanban de Aprovações (`/app/admin/aprovacoes`)

O Kanban organiza todas as viagens do seu time em 4 colunas em tempo real:

1. **Aguardando:** Viagens encerradas pelos colaboradores aguardando primeira análise.
2. **Em análise:** Viagens abertas pelo gestor para conferência detalhada.
3. **Aprovadas:** Viagens aprovadas pelo gestor. O Credly não processa pagamentos nem reembolsos.
4. **Rejeitadas:** Viagens reprovadas com apontamento de motivo.

#### Como avaliar uma viagem:
1. Clique no card da viagem para abrir o **Detalhe da Prestação de Contas**.
2. O sistema exibe:
   - Resumo geral da viagem (colaborador, destino, período e total solicitado).
   - Tabela detalhada de cada despesa com data, categoria, valor e comprovante.
   - **Alertas de Política:** indicação clara se a despesa está *Conforme*, em *Alerta* (ex: valor próximo do teto) ou *Violação* (ex: categoria não reembolsável ou sem comprovante).
   - **Visualização da Nota Fiscal:** clique na nota para abrir a imagem real através de link seguro pré-assinado (S3/MinIO).
3. **Decisão:**
   - **Para Aprovar:** clique em **"Aprovar viagem"** (ação de 1 clique). O card se moverá para a coluna *Aprovadas* e o colaborador receberá uma notificação.
   - **Para Rejeitar:** clique em **"Rejeitar viagem"**. O sistema abrirá um campo obrigatório para você redigir a **Justificativa da Rejeição** (mínimo de 5 caracteres). Essa justificativa fica gravada na trilha de auditoria e é enviada ao colaborador.

#### Aprovação em Lote (Bulk Approval):
Para gestores com alto volume de viagens:
- Viagens 100% conformes (sem nenhuma violação de política) exibem uma caixa de seleção.
- Selecione as viagens desejadas e clique em **"Aprovar Selecionadas"**.

---

### 3.2. Dashboard Gerencial e Previsão de Gastos (`/app/admin/dashboard`)

O Dashboard oferece visão analítica consolidada das finanças da sua empresa:

1. **Indicadores de Topo:**
   - **Total Gasto:** soma das despesas aprovadas no período selecionado.
   - **Viagens Aguardando:** volume de processos pendentes de decisão.
   - **Tempo Médio de Aprovação:** métrica calculada entre o envio pelo colaborador e a decisão do gestor.
2. **Gastos por Categoria:**
   - Gráfico de barras e tabela acessível discriminando os custos por Hospedagem, Alimentação, Transporte, Combustível, etc.
3. **Evolução Histórica Mensal:**
   - Comparativo mês a mês dos últimos 6 meses.
4. **Módulo Preditivo com IA / WMA (Média Móvel Ponderada):**
   - Projeção inteligente de despesas para os próximos 3 meses.
   - Utiliza pesos lineares ($1..N$) atribuindo maior relevância aos meses mais recentes, permitindo planejamento orçamentário seguro e antecipação de custos.
   - O botão **"Recalcular previsão"** grava a previsão da empresa na hora e é exclusivo do Admin.

### 3.3. Perfil Financeiro (somente leitura)

O Financeiro entra pelo mesmo login (`/login/admin-financeiro`) e acessa:

- **Dashboard** (`/app/financeiro/dashboard`): os mesmos indicadores, gráficos e previsão do Admin, sem o botão de recálculo nem os atalhos de aprovação.
- **Viagens da empresa** (`/app/financeiro/viagens`): todas as viagens do tenant, com status, período e a decisão do gestor.

O Financeiro não aprova nem rejeita viagens, não recalcula a previsão e não há módulo de pagamentos no produto.

---

## 4. Guia do Super Admin (`/app/super-admin/dashboard`)

Destinado aos administradores globais da plataforma Credly (`/login/superadmin`):

1. **Gestão de Tenants:**
   - Consulta de empresas cadastradas (`/app/super-admin/tenants`).
   - Ações de suspensão temporária e reativação de empresas com auditoria.
2. **Dashboard de Saúde da Plataforma:**
   - Contagem de empresas ativas vs suspensas.
   - Volume global de viagens criadas por mês.
   - Monitoramento de notas com falha de OCR em toda a infraestrutura.

---

## 5. Dúvidas Frequentes (FAQ)

### Posso aprovar minha própria viagem como gestor?
**Não.** A regra de governança da API impede autoaprovação (`403 Forbidden`). O botão é desabilitado no painel e rejeitado pelo backend para garantir conformidade e integridade contábil.

### O que acontece se o colaborador perder a conexão durante o registro?
O aplicativo mobile conta com armazenamento seguro local (`AsyncStorage`). A despesa pode ser registrada offline e será sincronizada automaticamente com o servidor assim que a conexão for restabelecida.

### Como garantir que uma empresa não veja dados da outra?
O Credly utiliza isolamento no nível do banco de dados através de **Row Level Security (RLS)** do PostgreSQL. Todas as consultas SQL injetam automaticamente o `tenant_id` derivado do token JWT assinado, impedindo vazamento de dados entre empresas.
