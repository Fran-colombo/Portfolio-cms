#!/usr/bin/env sh
# Deploy rápido: rebuild solo backend+frontend. Caddy se reusa.
set -e
cd "$(dirname "$0")/.."

if ! docker image inspect conkreto/caddy-duckdns:2 >/dev/null 2>&1; then
  echo "Primera vez: compilando Caddy+DuckDNS (esto sí tarda ~10 min, una sola vez)..."
  docker build -t conkreto/caddy-duckdns:2 ./caddy
fi

docker compose up -d --build backend frontend
docker compose up -d caddy
docker compose ps
