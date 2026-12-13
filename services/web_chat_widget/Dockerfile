# Образ сервиса web_chat_widget. Контекст сборки — корень репозитория.
FROM ghcr.io/astral-sh/uv:0.9 AS uv
FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH"

COPY --from=uv /uv /uvx /bin/

WORKDIR /app

# Зависимости только своего пакета workspace (без dev-группы и соседних сервисов).
COPY pyproject.toml uv.lock .python-version ./
COPY libs/ai_runner_client/pyproject.toml ./libs/ai_runner_client/pyproject.toml
COPY libs/ai_runner_client/src ./libs/ai_runner_client/src
COPY services/web_chat_widget/pyproject.toml ./services/web_chat_widget/pyproject.toml
COPY services/web_chat_widget/src ./services/web_chat_widget/src

RUN uv sync --frozen --no-dev --package web-chat-widget

RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin widget \
    && chown -R 10001:10001 /app
USER 10001

# Миграции схемы web_widget применяет one-shot контейнер db_upgrade,
# чтобы несколько реплик сервиса не гонялись за одну и ту же схему.
ENTRYPOINT ["sh", "-c", "exec uvicorn web_chat_widget.main:app --host 0.0.0.0 --port 8080"]
