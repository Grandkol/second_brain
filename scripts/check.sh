#!/bin/sh
set -u

unset UV_PROJECT_ENVIRONMENT UV_PYTHON
if uv sync --locked --no-editable; then
    setup=PASS
    result=0
else
    setup=FAIL
    result=1
fi
summary="Setup: $setup"

check() {
    label=$1
    shift
    if [ "$setup" = FAIL ]; then
        status="BLOCKED (setup failed)"
    elif "$@"; then
        status=PASS
    else
        status=FAIL
        result=1
    fi
    summary="${summary}
$label: $status"
}

check "Format" .venv/bin/ruff format --check src tests
check "Lint" .venv/bin/ruff check --no-fix src tests
check "Types" .venv/bin/mypy src tests
check "Tests" .venv/bin/pytest tests --ignore=tests/integration
check "PostgreSQL + pgvector" sh scripts/check-db.sh

printf '\n%s\n' "$summary"
exit "$result"
