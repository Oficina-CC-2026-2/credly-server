"""Rotas efetivas de um app FastAPI, já achatadas.

No FastAPI antigo `app.routes` trazia cada `APIRoute` com o prefixo e as dependências do
`include_router` aplicados. No FastAPI atual `include_router` guarda um `_IncludedRouter` preguiçoso
e `app.routes` não lista mais as rotas folha; quem percorre rotas (testes de RLS, de rotas
expostas) precisa passar por `iter_route_contexts`.
"""
from collections.abc import Iterator

from fastapi import FastAPI
from fastapi.routing import APIRoute, RouteContext, iter_route_contexts


def api_route_contexts(app: FastAPI) -> Iterator[RouteContext]:
    """Uma entrada por `APIRoute` do app (caminho completo, `endpoint`, `dependant` com o include)."""
    for context in iter_route_contexts(app.routes):
        if isinstance(context.original_route, APIRoute):
            yield context


def route_paths(app: FastAPI) -> list[str]:
    """Caminho de toda rota do app, inclusive as de `include_router` e as do Starlette (docs)."""
    return [context.path or "" for context in iter_route_contexts(app.routes)]
