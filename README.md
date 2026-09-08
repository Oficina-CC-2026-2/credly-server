# Credly Server

API do Credly em FastAPI, executada pelo Uvicorn e organizada pela direção das
dependências da Clean Architecture.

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

## Execução local

Crie um ambiente virtual e instale as dependências:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
```

Inicie o servidor com recarga automática:

```bash
uvicorn app.main:app --reload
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
pytest
```
