#!/bin/sh
set -u

result=0
blocked_by=
summary=

check() {
    label=$1
    hint=$2
    shift 2
    if [ -n "$blocked_by" ]; then
        status="BLOCKED ($blocked_by failed)"
    elif "$@"; then
        status=PASS
    else
        status=FAIL
        result=1
        printf '%s: %s\n' "$label" "$hint" >&2
    fi
    summary="${summary}
$label: $status"
}

compose() {
    docker compose --env-file /dev/null -p "$project" -f compose.yaml "$@"
}

cleanup() {
    code=0
    compose down -v || code=1
    docker image rm --no-prune "$project:local" >/dev/null || code=1
    return "$code"
}

prepare_db() {
    printf 'Compose project: %s\n' "$project"
    docker compose version || return 1
    docker build --force-rm -t "$project:local" . || return 1
    image_built=yes
    trap cleanup EXIT
    compose up --no-build --wait --wait-timeout 60 db
}

unset UV_PROJECT_ENVIRONMENT UV_PYTHON
check "Setup" "Check uv, downloads and uv.lock against pyproject.toml." uv sync --locked --no-editable
if [ "$status" = FAIL ]; then
    blocked_by=setup
fi

check "Format" "Run ruff format on the listed files." .venv/bin/ruff format --check src tests
check "Lint" "Fix the listed Ruff violations." .venv/bin/ruff check --no-fix src tests
check "Types" "Fix the listed mypy errors." .venv/bin/mypy src tests
check "Tests" "Restore required package and capture tests." \
    .venv/bin/pytest -v --tb=no -rN tests --ignore=tests/integration \
    --required-tests=tests/required/local.txt

blocked_by=
image_built=no
project="sb-check-$(cat /proc/sys/kernel/random/uuid)" || exit 1
check "Database setup" "Start Docker with Compose. Check image downloads and the PostgreSQL healthcheck (60s limit)." prepare_db
if [ "$status" = FAIL ]; then
    blocked_by="database setup"
fi
check "PostgreSQL + pgvector" "Check the pinned pgvector image and the required ranking test." compose run --rm --no-deps -T client

check "Backup + restore" "Check the isolated Restic and PostgreSQL recovery drill." \
    compose run --rm --no-deps -T --user postgres client .venv/bin/python -B -m pytest \
    -p no:cacheprovider -v --tb=no -rN tests/integration/test_backup.py --required-tests=tests/required/backup.txt

check "PostgreSQL + capture" "Check required delivery and restart tests." \
    compose run --rm --no-deps -T client .venv/bin/python -m pytest -v --tb=no -rN \
    tests/integration/test_delivery.py tests/integration/test_recovery.py \
    --required-tests=tests/required/capture.txt

check "PostgreSQL + tasks" "Check task deadlines, retries and reminder delivery." \
    compose run --rm --no-deps -T client .venv/bin/python -m pytest -v --tb=no -rN \
    tests/integration/test_task*.py --required-tests=tests/required/tasks.txt --automation

if [ "$image_built" = yes ]; then
    blocked_by=
    check "Cleanup" "Follow docs/operations/check.md for $project." cleanup
    trap - EXIT
fi
printf '%s\n' "$summary"
exit "$result"
