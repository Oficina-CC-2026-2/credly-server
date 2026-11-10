# Apresentação das implementações do Credly Server por branch

**Projeto:** Credly Server  
**Período analisado:** 1 a 11 de setembro de 2026  
**Branch consolidada:** `merge`  
**Objetivo:** apresentar o que foi construído, a divisão das entregas entre as
branches e o resultado obtido após a integração.

## Visão geral

O projeto implementou a base de segurança e multi-tenancy do backend do Credly,
uma plataforma corporativa de planejamento de viagens e gestão de despesas. O
resultado disponível na branch `merge` reúne uma API FastAPI estruturada em
Clean Architecture, autenticação local com JWT, controle de acesso por papéis,
isolamento de dados por empresa, proteção adicional no PostgreSQL e documentação
interativa no Swagger.

As entregas foram divididas em quatro linhas de trabalho. A `main` estabeleceu a
base técnica. A `auth` implementou identidade e sessão. A `multi-tenants`
implementou autorização e isolamento. A `merge` reuniu essas frentes, resolveu
as incompatibilidades e documentou o contrato final.

```mermaid
flowchart LR
    M[main<br/>Base FastAPI e uv]
    A[auth<br/>Login JWT e sessão]
    T[multi-tenants<br/>RBAC tenant e RLS]
    G[merge<br/>Integração documentação e ajustes]

    M --> A
    M --> T
    A --> G
    T --> G
```

## Resumo das responsabilidades

| Branch | Responsabilidade principal | Entregas |
|---|---|---|
| `main` | Fundação do backend | FastAPI, Uvicorn, Docker, PostgreSQL, Clean Architecture e gerenciamento com `uv` |
| `auth` | Autenticação e ciclo de sessão | Hash de senha, login, JWT, refresh, logout, perfil e rate limit |
| `multi-tenants` | Autorização e isolamento de dados | Modelos, RBAC, contexto de tenant, repositório seguro, RLS, índices e testes cross-tenant |
| `merge` | Consolidação das frentes | Resolução de conflitos, compatibilidade entre módulos, OpenAPI, README e estabilização dos testes |

## Branch main

### Objetivo

Criar a fundação executável do serviço e definir o padrão estrutural seguido
pelas demais branches.

### Implementações

- aplicação FastAPI executada pelo Uvicorn;
- endpoints técnicos `GET /` e `GET /health`;
- organização inicial segundo a direção de dependências da Clean Architecture;
- Dockerfile e Docker Compose com serviço da API e PostgreSQL;
- Python 3.12 definido em `.python-version`;
- dependências declaradas no `pyproject.toml` e fixadas no `uv.lock`;
- comandos de desenvolvimento e testes executados com `uv`;
- documentação inicial do fluxo de instalação e execução.

### Commits relacionados

| Commit | Entrega |
|---|---|
| `4f21658` | início do projeto FastAPI com Docker e PostgreSQL |
| `80f108f` | estrutura com Clean Architecture e `uv` |
| `155d954` | migração do gerenciamento de dependências para `uv` |
| `59574af` | documentação do fluxo de desenvolvimento com `uv` |

### Resultado

A `main` forneceu o ponto de partida comum para as implementações de segurança.
Os dois commits mais recentes dessa branch não pertencem à ancestralidade Git da
`merge`, mas suas mudanças funcionais já existem na integração em versões mais
completas.

## Branch auth

### Objetivo

Implementar a identificação segura do usuário e o ciclo de vida da sessão sem
acoplar as regras de negócio ao FastAPI, SQLAlchemy ou Redis.

### Login e proteção de senha

- endpoint `POST /auth/login` com e-mail e senha;
- normalização do e-mail antes da consulta;
- armazenamento de senha apenas como hash Argon2id;
- comparação de senha fora do event loop;
- comparação contra hash dummy quando o usuário não existe;
- resposta uniforme `Credenciais inválidas` para e-mail inexistente, senha
  incorreta e usuário inativo;
- usuário inativo tratado como 401;
- respostas com tokens marcadas como `no-store`.

### Rate limit

- controle por endereço IP no Redis;
- cinco falhas consecutivas em uma janela de 15 minutos;
- bloqueio temporário após atingir o limite;
- resposta 429 com o header `Retry-After` durante o bloqueio;
- transições atômicas implementadas em Lua;
- limpeza do contador após login válido antes do bloqueio.

### JWT

- assinatura HS256 usando segredo de variável de ambiente;
- access token com validade de 30 minutos;
- refresh token com validade de sete dias;
- claims `sub`, `tenant_id`, `role`, `type`, `iat`, `exp`, `iss`, `aud` e `jti`;
- validação de assinatura, algoritmo, emissor, audiência, expiração e claims;
- exceções específicas para expiração, assinatura, claim ausente, tipo incorreto,
  algoritmo, token prematuro e formato inválido;
- `tenant_id` nulo somente para `super_admin`;
- rejeição de refresh token quando uma rota exige access token.

### Sessão e perfil

- `POST /auth/refresh` para emitir um novo access token;
- denylist de refresh tokens no Redis;
- `POST /auth/logout` idempotente, com retorno 204;
- TTL da revogação igual ao tempo restante do token;
- `GET /auth/me` protegido por Bearer token;
- retorno de identidade, papel, tenant e nome do tenant;
- retorno 404 quando o usuário do token já não existe.

### Commits relacionados

| Commit | Entrega |
|---|---|
| `69c6168` | hash de senha, login e rate limit |
| `47ca53d` | geração e validação JWT, refresh, logout e perfil |
| `a2e7f96` | documentação da frente de autenticação |

## Branch multi-tenants

### Objetivo

Garantir que a identidade autenticada determine o escopo dos dados e que um
usuário não consiga acessar ou gravar informações pertencentes a outra empresa.

### Modelagem

- entidade `Tenant` com UUID, nome, CNPJ, plano e data de criação;
- entidade `User` associada opcionalmente a um tenant;
- papéis `super_admin`, `admin`, `financeiro` e `colaborador`;
- e-mail único dentro de cada tenant;
- restrição que exige tenant para papéis comuns e proíbe tenant no super admin;
- campos de perfil, departamento, gestor e chave Pix;
- migrations Alembic reversíveis;
- seed com duas empresas e usuários de todos os papéis.

### RBAC

- dependency `require_role()` para proteger rotas;
- negação por padrão;
- comparação exata de papéis permitidos;
- ausência de herança automática entre papéis;
- resposta 401 para falta de autenticação;
- resposta 403 para papel sem permissão.

### Isolamento por tenant

- extração do `tenant_id` somente da identidade JWT validada;
- armazenamento do tenant corrente em `ContextVar` durante a requisição;
- filtro automático por tenant no repositório base;
- sobrescrita de `tenant_id` enviado pelo cliente durante criação;
- bloqueio de transferência de registros entre tenants durante atualização;
- resposta 404 para recursos fora do escopo, reduzindo risco de IDOR;
- consulta sem escopo disponível apenas por caminho explícito e auditado.

### Row Level Security

- RLS habilitado e forçado na tabela de usuários;
- role PostgreSQL restrita para execução da API;
- policy baseada em `app.current_tenant`;
- configuração do tenant no checkout da conexão SQLAlchemy;
- limpeza de tenant e role no check-in do pool;
- índices compostos por tenant e e-mail e por tenant e role.

### Testes de segurança

Os testes cobrem consulta e criação com isolamento, tentativa de IDOR, acesso
indevido entre papéis, payload com tenant adulterado, token expirado, assinatura
alterada, requisição sem autenticação e consulta global de super admin.

### Commits relacionados

| Commit | Entrega |
|---|---|
| `cc4d362` | modelos e migrations de tenant e usuário |
| `c73f129` | middleware e repositório com isolamento por tenant |
| `e4f6678` | RLS e índices compostos no PostgreSQL |
| `bfbb2b4` | middleware de RBAC |
| `6e82199` | testes automatizados de isolamento cross-tenant |

## Branch merge

### Objetivo

Consolidar autenticação e multi-tenancy em uma aplicação executável, mantendo a
direção arquitetural e um contrato HTTP verificável.

### Integração realizada

- resolução dos conflitos entre modelos, settings, migrations e composition root;
- adoção dos modelos canônicos em `app/db/postgres/models.py`;
- compatibilidade para os imports públicos criados nas issues anteriores;
- composição de PostgreSQL, Redis, login, tokens, denylist e perfil em
  `app/main.py`;
- inclusão das rotas de autenticação, sistema e demonstração de segurança;
- alinhamento do Docker Compose com PostgreSQL na porta 5433 e Redis na 6379;
- configuração unificada por `.env`;
- correções nos testes após a integração.

### Swagger e documentação

- exemplos Pydantic para todos os schemas de `/auth`;
- descrições das respostas de erro;
- esquema `BearerAuth` no OpenAPI;
- login e chamada de `/auth/me` inteiramente pelo Swagger;
- exemplo de JWT decodificado com `tenant_id` e `role`;
- README abrangendo arquitetura, execução, banco, segurança e testes.

### Commits relacionados

| Commit | Entrega |
|---|---|
| `fffded3` | merge das frentes de autenticação e multi-tenancy |
| `be66650` | documentação OpenAPI dos endpoints de autenticação |
| `7011c67` | revisão geral do README |
| `faf1760` | ajustes dos testes após o merge |

## Resultado consolidado

O fluxo principal implementado funciona da seguinte forma:

```mermaid
sequenceDiagram
    participant U as Usuário
    participant API as FastAPI
    participant PG as PostgreSQL
    participant R as Redis

    U->>API: POST /auth/login
    API->>R: verifica bloqueio do IP
    API->>PG: consulta usuário normalizado
    API->>API: verifica Argon2id
    API->>R: limpa ou registra tentativa
    API-->>U: access token e refresh token
    U->>API: GET /auth/me com Bearer
    API->>API: valida HS256 e claims
    API->>PG: consulta usuário pelo sub
    API-->>U: perfil com tenant e role
```

O `tenant_id` usado para autorização e isolamento nunca é aceito do body, query
string ou header personalizado. Ele nasce no banco durante o login, é carregado
no JWT assinado e só entra no contexto da requisição depois da validação do token.

## Evidências e validação

| Área | Evidência |
|---|---|
| Arquitetura | teste impede imports de infraestrutura nas camadas internas |
| Login | cenários de sucesso, falha uniforme, usuário inativo e indisponibilidade |
| Senhas | Argon2id, hash dummy e ausência de senha em banco e logs |
| JWT | assinatura, expiração, claims obrigatórios, tipo e super admin |
| Sessão | refresh, denylist, logout idempotente e perfil autenticado |
| OpenAPI | quatro rotas de auth, exemplos, respostas e `BearerAuth` |
| RBAC | 401, 403 e permissão exata por papel |
| Multi-tenancy | filtro, anti-IDOR, proteção de escrita e RLS |
| Integração | workflow de segurança com PostgreSQL, migration e seed |

Na validação mais recente da implementação documental, os testes focados em
autenticação e OpenAPI aprovaram 40 cenários. A suíte geral aprovou 44 cenários e
apresentou três falhas nos testes locais de S1-06, S1-07 e S1-08 relacionadas ao
banco sem seed e ao compartilhamento de conexões `asyncpg` entre event loops. Os
testes de integração devem ser executados com PostgreSQL migrado e populado, em
processos separados.

## Estado atual e próximos passos

A branch `merge` é a referência funcional mais completa do trabalho da Sprint 1.
Ela está 12 commits à frente e dois commits atrás da `origin/main`. Esses dois
commits da `main` tratam de `uv` e README, conteúdos já contemplados de forma mais
abrangente na `merge`; antes do PR final, recomenda-se registrar a integração da
`main` preservando as versões atuais da `merge` durante a resolução dos conflitos.

Os próximos incrementos do produto podem usar essa fundação para implementar os
módulos de viagens, despesas, aprovação e reembolso. Antes de produção, as rotas
de demonstração `/test-s1-05/*` e `/test-s1-06/*` devem ser removidas ou
desabilitadas, e a suíte de integração deve possuir ciclo de banco e event loop
totalmente isolado.
