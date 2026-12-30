FROM ghcr.io/astral-sh/uv:0.11.12@sha256:3a59a3cdd5f7c217faa36e32dbc7fddbb0412889c2a0a5229f6d790e5a019dd7 AS tools
FROM restic/restic:0.18.1@sha256:39d9072fb5651c80d75c7a811612eb60b4c06b32ffe87c2e9f3c7222e1797e76 AS restic
FROM python:3.13.13-slim-bookworm@sha256:355bfa66770995d7e9a0da4b3473b44d0cb451f6b56f5615ad9c39e3c4eca03f AS app
COPY --from=tools /uv /usr/local/bin/uv
WORKDIR /check
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --group integration --no-cache --no-install-project
FROM pgvector/pgvector:1.0.0-pg17@sha256:5b07d56d9dff59b4dcfa6bb385f1870c9c4a2f30389bab4444e8d361e0739061 AS backup
ARG BACKUP_UID=999
RUN test "$BACKUP_UID" -gt 0 && usermod --uid "$BACKUP_UID" postgres
COPY --from=restic /usr/bin/restic /usr/local/bin/restic
COPY --from=app /usr/local/ /usr/local/
COPY --from=app /check/ /check/
COPY src/second_brain/*.py /check/src/second_brain/
WORKDIR /check
ENV PYTHONPATH=/check/src
USER postgres
ENTRYPOINT ["/check/.venv/bin/python", "-B", "-m", "second_brain.backup"]

FROM backup AS client
USER root
ENTRYPOINT []
COPY tests/__init__.py tests/conftest.py tests/disk.py tests/test_capture.py tests/
COPY tests/integration/ tests/integration/
COPY tests/required/ tests/required/
CMD [".venv/bin/pytest", "-v", "tests/integration/test_pgvector.py", "--required-tests=tests/required/pgvector.txt"]
