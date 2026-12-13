#!/usr/bin/env bash
# Идемпотентная подготовка роли и БД клиентских сервисов в PostgreSQL ядра ai-runner.
#
# Пароли не хардкодятся: пользователь, пароль и имя БД разбираются из DATABASE_URL
# (переменная окружения или корневой .env). Скрипт можно запускать повторно.
#
# Переопределяемые переменные:
#   DATABASE_URL                  — обязательно (env или .env)
#   AI_RUNNER_POSTGRES_CONTAINER   — имя контейнера PostgreSQL ядра (default: ai-runner-loc-postgres-1)
#   POSTGRES_SUPERUSER             — суперпользователь PostgreSQL (default: postgres)
#   ENV_FILE                       — путь к .env (default: <repo>/.env)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(dirname "$SCRIPT_DIR")"
ENV_FILE="${ENV_FILE:-$REPO_ROOT/.env}"

# Читает значение KEY из .env (минимальный парсер: KEY=value, export KEY=value, кавычки, инлайн-комментарии).
_env_from_file() {
    local name="$1"
    [[ -f "$ENV_FILE" ]] || return 0
    python3 - "$ENV_FILE" "$name" <<'PY'
import re
import sys

path, name = sys.argv[1], sys.argv[2]
pattern = re.compile(rf"^\s*(?:export\s+)?{re.escape(name)}\s*=\s*(.*)$")
with open(path, encoding="utf-8") as handle:
    for raw in handle:
        match = pattern.match(raw)
        if not match:
            continue
        value = match.group(1).strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
        print(value)
        break
PY
}

# Приоритет: переменная окружения -> .env -> значение по умолчанию.
resolve_var() {
    local name="$1" default_value="${2:-}" value
    value="${!name:-}"
    if [[ -z "$value" ]]; then
        value="$(_env_from_file "$name")"
    fi
    if [[ -z "$value" ]]; then
        value="$default_value"
    fi
    printf '%s' "$value"
}

DATABASE_URL="$(resolve_var DATABASE_URL)"
if [[ -z "$DATABASE_URL" ]]; then
    echo "ERROR: DATABASE_URL не задан (ни в окружении, ни в $ENV_FILE)" >&2
    exit 1
fi

CONTAINER="$(resolve_var AI_RUNNER_POSTGRES_CONTAINER ai-runner-loc-postgres-1)"
SUPERUSER="$(resolve_var POSTGRES_SUPERUSER postgres)"

# Разбор DATABASE_URL без утечки пароля в argv других процессов (передаём через окружение).
# Поддерживаются схемы postgresql:// и postgresql+psycopg:// (SQLAlchemy 2.0 + psycopg v3).
CREDENTIALS="$(DATABASE_URL="$DATABASE_URL" python3 - <<'PY'
import os
from urllib.parse import unquote, urlsplit

SUPPORTED_SCHEMES = {"postgresql", "postgresql+psycopg"}

raw = os.environ["DATABASE_URL"].strip()
if "://" not in raw:
    raise SystemExit(
        "ERROR: DATABASE_URL должен быть вида "
        "postgresql+psycopg://user:password@host:port/dbname (или postgresql://...)"
    )
scheme, _, rest = raw.partition("://")
if scheme not in SUPPORTED_SCHEMES:
    raise SystemExit(
        f"ERROR: неподдерживаемая схема DATABASE_URL '{scheme}' "
        "(ожидается postgresql:// или postgresql+psycopg://)"
    )
parts = urlsplit("postgresql://" + rest)
user = unquote(parts.username or "")
password = unquote(parts.password or "")
dbname = unquote((parts.path or "").lstrip("/")) or "ai_runner_clients"
host = parts.hostname or "127.0.0.1"
port = parts.port or 5432
print("\t".join([user, password, dbname, host, str(port)]))
PY
)"

IFS=$'\t' read -r DB_USER DB_PASSWORD DB_NAME DB_HOST DB_PORT <<<"$CREDENTIALS"

if [[ -z "$DB_USER" || -z "$DB_NAME" ]]; then
    echo "ERROR: не удалось разобрать пользователя и имя БД из DATABASE_URL" >&2
    exit 1
fi

command -v docker >/dev/null 2>&1 || {
    echo "ERROR: docker не найден в PATH" >&2
    exit 1
}
if ! docker inspect "$CONTAINER" >/dev/null 2>&1; then
    echo "ERROR: контейнер PostgreSQL '$CONTAINER' не найден (переопределите AI_RUNNER_POSTGRES_CONTAINER)" >&2
    exit 1
fi

echo "==> Инициализация БД '$DB_NAME' и роли '$DB_USER' в контейнере '$CONTAINER' (target $DB_HOST:$DB_PORT)"

# format('%I') экранирует идентификаторы, format('%L') — строковые литералы (пароль, имя БД).
docker exec -i \
    -e PGPASSWORD="" \
    "$CONTAINER" psql -v ON_ERROR_STOP=1 -X -q \
    -U "$SUPERUSER" -d postgres \
    -v role="$DB_USER" \
    -v role_password="$DB_PASSWORD" \
    -v dbname="$DB_NAME" \
    <<'SQL'
\set QUIET on

-- 1. Роль клиента: создаём, если отсутствует.
SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', :'role', :'role_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'role')
\gexec

-- 1a. Синхронизируем пароль существующей роли с DATABASE_URL.
SELECT format('ALTER ROLE %I WITH LOGIN PASSWORD %L', :'role', :'role_password')
WHERE EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'role')
\gexec

-- 2. База данных с владельцем-ролью клиента.
SELECT format('CREATE DATABASE %I OWNER %I', :'dbname', :'role')
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'dbname')
\gexec

-- 3. Права владельца (нужны для CREATE SCHEMA IF NOT EXISTS "tg_bot" / "web_widget" в ai-migrate).
SELECT format('GRANT ALL PRIVILEGES ON DATABASE %I TO %I', :'dbname', :'role')
WHERE EXISTS (SELECT 1 FROM pg_database WHERE datname = :'dbname')
\gexec
SQL

echo "==> Готово: БД '$DB_NAME' доступна роли '$DB_USER'."
