#!/bin/sh
# What the demo's container does: "build" once, while the image is made, and "serve" at every
# start. PostgreSQL and the app share the container. Nothing in it has to last: when it stops,
# the guests' copies are gone, and the next start has the sample data again.
set -eu

data="$HOME/postgresql"

postgres() {
    pg_ctl --pgdata="$data" --log="$HOME/postgresql.log" --silent --wait "$1"
}

case "$1" in
build)
    initdb --pgdata="$data" --username=app --auth=trust --encoding=UTF8 --locale=C.UTF-8 >/dev/null
    cat >>"$data/postgresql.conf" <<'SETTINGS'
listen_addresses = '127.0.0.1'
unix_socket_directories = '/tmp'
shared_buffers = 32MB
max_connections = 40
# Data that nobody needs back doesn't have to survive a crash. That makes copying it quick.
fsync = off
synchronous_commit = off
full_page_writes = off
SETTINGS
    postgres start
    createdb --host=127.0.0.1 demo
    alembic upgrade head
    python -m dealpilot.demo.build
    postgres stop
    ;;
serve)
    postgres start
    # Each request takes one connection, so there have to be fewer of them than max_connections.
    exec uvicorn dealpilot.demo.app:create_demo_app --factory --host 0.0.0.0 \
        --port "${PORT:-8000}" --limit-concurrency 30
    ;;
esac
