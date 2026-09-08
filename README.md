# Credly Server

API do Credly em FastAPI, executada pelo Uvicorn, gerenciada pelo uv e
organizada pela direção das dependências da Clean Architecture.

## Estrutura

```text
app/
├── domain/            # entidades e regras de negócio sem frameworks
├── application/       # casos de uso e seus resultados
├── infrastructure/    # configuração e adaptadores externos
├── presentation/http/ # rotas e schemas do FastAPI
└── main.py             # composition root da aplicação
```

O código das camadas internas não importa FastAPI. Como a API ainda não possui
regras de negócio, `domain` e `application` não contêm módulos artificiais para
os endpoints técnicos. `app/main.py` conecta as implementações concretas e
expõe `app`, o ponto de entrada consumido pelo Uvicorn.

## Pré-requisito

Instale o [uv](https://docs.astral.sh/uv/getting-started/installation/). O uv
instala a versão correta do Python, cria o ambiente virtual e sincroniza as
dependências registradas em `pyproject.toml` com as versões de `uv.lock`.

## Execução local

Sincronize o ambiente, incluindo as dependências de desenvolvimento:

```bash
uv sync --locked
```

Inicie o servidor com recarga automática:

```bash
uv run --no-sync uvicorn app.main:app --reload
```

A API ficará disponível em `http://localhost:8000`. A documentação interativa
fica em `http://localhost:8000/docs`.

## Docker Compose

```bash
docker compose up --build
```

Sem um arquivo `.env`, o Postgres usa `credly` como usuário, senha e nome do
banco. Esses valores podem ser sobrescritos por `POSTGRES_USER`,
`POSTGRES_PASSWORD` e `POSTGRES_DB`.

## Testes

```bash
uv run --no-sync pytest
```
