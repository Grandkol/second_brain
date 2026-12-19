FROM ghcr.io/astral-sh/uv:0.11.12@sha256:3a59a3cdd5f7c217faa36e32dbc7fddbb0412889c2a0a5229f6d790e5a019dd7 AS tools
FROM python:3.13.13-slim-bookworm@sha256:355bfa66770995d7e9a0da4b3473b44d0cb451f6b56f5615ad9c39e3c4eca03f
COPY --from=tools /uv /usr/local/bin/uv
WORKDIR /check
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --group integration --no-cache --no-install-project
COPY src/second_brain/*.py src/second_brain/
ENV PYTHONPATH=/check/src
COPY tests/__init__.py tests/conftest.py tests/disk.py tests/test_capture.py tests/
COPY tests/integration/ tests/integration/
COPY tests/required/ tests/required/
CMD [".venv/bin/pytest", "-v", "tests/integration/test_pgvector.py", "--required-tests=tests/required/pgvector.txt"]
