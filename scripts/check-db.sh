#!/bin/sh
set -eu

project="sb-check-$(cat /proc/sys/kernel/random/uuid)"

compose() {
    docker compose --env-file /dev/null -p "$project" -f compose.yaml "$@"
}

cleanup() {
    status=$?
    compose down -v || status=1
    docker image rm --no-prune "$project:local" >/dev/null || status=1
    exit "$status"
}

docker build --force-rm -t "$project:local" .
trap cleanup EXIT
compose up --no-build --wait --wait-timeout 60 db
compose run --rm --no-deps -T client
