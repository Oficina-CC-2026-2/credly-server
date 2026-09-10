# ADR 001: Arquitetura de Multi-Tenancy (Isolamento de Inquilinos)

## Data
2026-09-10

## Status
Aceito

## Contexto
O *Credly Server* é uma plataforma SaaS B2B projetada para atender múltiplas organizações (tenants/inquilinos). Como requisito arquitetural e de segurança crítico (AppSec), é imperativo garantir que os dados de uma organização jamais sejam acessados, vazados ou alterados por outra organização (mitigação de *Insecure Direct Object References* - IDOR, e isolamento de dados).

Existem três abordagens principais para resolver o multi-tenancy em bancos de dados relacionais:
1. **Banco de Dados por Tenant:** Um banco de dados físico para cada cliente.
2. **Schema por Tenant:** Um único banco de dados, mas com schemas separados (`tenant_a.user`, `tenant_b.user`) gerenciados de forma isolada.
3. **Schema Compartilhado com RLS (Row Level Security):** Todas as organizações compartilham as mesmas tabelas (`public.user`), mas cada linha possui uma coluna de identificação (`tenant_id`), e o isolamento é reforçado logicamente via políticas de banco de dados e aplicação.

O sistema exige, simultaneamente, forte isolamento e a capacidade de realizar análises e agregações globais (Dashboard de Super Admin - *Costly*), consolidando dados transversais aos tenants de forma eficiente.

## Decisão
Optou-se pelo **Schema Compartilhado utilizando Row Level Security (RLS) nativa do PostgreSQL**, em conjunto com a injeção automática de filtros na camada de repositório (SQLAlchemy).

## Justificativa

A decisão contra a abordagem de **Schema-por-Tenant** fundamentou-se em dois eixos principais:

1. **Complexidade Insustentável das Migrations:** 
   Na abordagem de Schema-por-Tenant, uma atualização no banco de dados exige a execução das *migrations* iterando por cada schema existente. Com o crescimento exponencial da base de clientes projetado para o produto, a complexidade operacional e o tempo necessário para atualizações de DDL tornam-se proibitivos e propensos a falhas parciais. 

2. **Inviabilidade de Consultas Cross-Tenant:** 
   O requisito do painel global de Super Administração necessita agregar e cruzar dados de múltiplos inquilinos. Em um modelo de schemas isolados, o banco de dados precisaria realizar manobras complexas (ex: `UNION ALL` sobre dezenas ou centenas de schemas) que rapidamente quebram o plano de execução (*query planner*) do PostgreSQL, resultando em degradação catastrófica de performance.

A adoção do **Schema Compartilhado com RLS** soluciona ambas as limitações de maneira elegante:
- **Operação Otimizada:** As migrations rodam uma única vez na tabela compartilhada.
- **Isolamento Robusto:** A política RLS age no nível do *kernel* do PostgreSQL. Nenhuma query consegue enxergar dados de outro tenant a menos que o contexto da conexão informe o banco de forma explícita.
- **Defesa em Profundidade:** Combinando o isolamento a nível de aplicação (via ContextVar e SQLAlchemy `_base_query()`) com o isolamento no PostgreSQL (RLS com validação de `current_setting`), criamos um modelo onde falhas humanas de codificação (vulnerabilidades na camada lógica) são imediatamente contidas pelo banco de dados.

## Consequências

- **Obrigatório Indexação:** O filtro de `tenant_id` estará presente na esmagadora maioria das queries. Para não degradar a performance à medida que a base cresce, definiu-se como padrão arquitetural que toda tabela indexável *deve* possuir um índice composto iniciando pela chave `tenant_id`.
- **Gerenciamento do Pool de Conexões:** Exige-se extremo rigor na camada do SQLAlchemy para assegurar a limpeza (*reset*) do parâmetro de sessão do PostgreSQL (`app.current_tenant`) no ciclo de devolução da conexão (*checkin* / *checkout*). O não cumprimento desta regra resultaria em reutilização indevida do contexto e vazamento crítico de dados entre requisições (Pool Leak).
- **Sobrecarga Computacional Mínima:** O uso contínuo de avaliação de políticas RLS impõe um *overhead* computacional leve por linha validada, absorvível dada a forte indexação composta.
