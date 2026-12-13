# Образ интеграционных тестов (сервис ai-runner-clients-test, профиль test).
# Контекст сборки — корень репозитория. В отличие от Dockerfile.migrate ставим
# dev-группу (pytest, pytest-asyncio) и все пакеты workspace, чтобы тесты могли
# импортировать и libs/ai_runner_client, и любой сервис из services/.
FROM ghcr.io/astral-sh/uv:latest AS uv
FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

COPY --from=uv /uv /uvx /bin/

WORKDIR /workspace

COPY pyproject.toml uv.lock .python-version ./
COPY libs ./libs
COPY services ./services
COPY tests ./tests

# Без --no-dev: pytest и pytest-asyncio нужны внутри контейнера.
RUN uv sync --frozen --all-packages

RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin appuser \
    && chown 10001:10001 /workspace
ENV PATH="/workspace/.venv/bin:$PATH"
USER 10001

# Исходники монтируются извне (:ro), поэтому тесты читают актуальный код хоста.
CMD ["pytest", "tests/integration"]
