# Two images. docker-compose.yml builds "app". A plain `docker build .` makes the last one, the
# demo, because a free host can't choose (ADR-013).
FROM python:3.12-slim AS app

COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /usr/local/bin/uv

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH"

# Dependencies first, so code changes don't invalidate this layer.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY README.md alembic.ini ./
COPY migrations ./migrations
COPY src ./src
# Compiled now: the user below may not write here, so every start would compile it again.
RUN uv sync --frozen --no-dev && python -m compileall -q src

RUN useradd --create-home app
USER app

EXPOSE 8000


# The app, a PostgreSQL of its own, and the sample data in it.
FROM app AS demo

USER root
RUN mkdir /etc/postgresql-common \
    && echo "create_main_cluster = false" > /etc/postgresql-common/createcluster.conf \
    && apt-get update \
    && apt-get install --yes --no-install-recommends postgresql \
    && rm -rf /var/lib/apt/lists/* \
    && ln -s /usr/lib/postgresql/*/bin /usr/local/postgresql

COPY data ./data
COPY demo ./demo
ENV PATH="/usr/local/postgresql:$PATH" \
    DATABASE_URL=postgresql+asyncpg://app@127.0.0.1/demo
USER app
RUN sh demo/run.sh build

CMD ["sh", "demo/run.sh", "serve"]
