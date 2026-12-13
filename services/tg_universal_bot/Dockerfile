# Образ сервиса tg_universal_bot. Контекст сборки — корень репозитория.
FROM ghcr.io/astral-sh/uv:0.9 AS uv
FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH"

COPY --from=uv /uv /uvx /bin/

WORKDIR /app

# Устанавливаем зависимости только своего пакета workspace (без dev-группы).
COPY pyproject.toml uv.lock .python-version ./
COPY libs/ai_runner_client/pyproject.toml ./libs/ai_runner_client/pyproject.toml
COPY libs/ai_runner_client/src ./libs/ai_runner_client/src
COPY services/tg_universal_bot/pyproject.toml ./services/tg_universal_bot/pyproject.toml
COPY services/tg_universal_bot/src ./services/tg_universal_bot/src

RUN uv sync --frozen --no-dev --package tg-universal-bot

RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin bot \
    && chown -R 10001:10001 /app
USER 10001

# Миграции схемы tg_bot применяются перед стартом процесса.
ENTRYPOINT ["sh", "-c", "ai-migrate tg_universal_bot upgrade head && exec python -m tg_universal_bot.main"]
