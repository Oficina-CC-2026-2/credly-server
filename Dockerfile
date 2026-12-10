FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    tesseract-ocr \
    tesseract-ocr-por \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.12.12 /uv /uvx /bin/

WORKDIR /code

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PATH="/code/.venv/bin:$PATH"

COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

COPY ./app ./app
COPY ./alembic ./alembic
COPY alembic.ini ./

# API, worker, beat, migrate e seed usam esta imagem e rodam sem root. O código fica somente
# leitura para o usuário; o que precisa de escrita (temporários do Tesseract, cache do uv) vai
# para /tmp, que o compose de homologação monta como tmpfs.
RUN groupadd --system --gid 10001 credly \
    && useradd --system --uid 10001 --gid credly --home-dir /nonexistent --no-create-home \
       --shell /usr/sbin/nologin credly
ENV HOME=/tmp \
    UV_CACHE_DIR=/tmp/uv-cache
USER credly

EXPOSE 8000

CMD ["uv", "run", "--no-sync", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--no-server-header", "--log-config", "app/infrastructure/uvicorn_logging.json"]