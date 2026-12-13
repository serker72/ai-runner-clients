#!/usr/bin/env bash
set -euo pipefail

ENV_FILE="${1:-.env}"
TEST_ENV_FILE="${2:-.env.test}"
FORCE="${FORCE:-0}"

if [ ! -f "$ENV_FILE" ]; then
  echo "Ошибка: не найден $ENV_FILE" >&2
  exit 1
fi

if [ -f "$TEST_ENV_FILE" ] && [ "$FORCE" != "1" ]; then
  echo "$TEST_ENV_FILE already exists, keeping it (FORCE=1 to regenerate)"
  exit 0
fi

umask 077
cp "$ENV_FILE" "$TEST_ENV_FILE"

# Заменяем все вхождения ai-runner-loc на ai-runner-test
sed -i 's/ai-runner-loc/ai-runner-test/g' "$TEST_ENV_FILE"

# Выставляем AI_RUNNER_API_KEY=change-me
sed -i 's/^[[:space:]]*AI_RUNNER_API_KEY=.*/AI_RUNNER_API_KEY=change-me/' "$TEST_ENV_FILE"

# Заменяем пароль на change-me в RABBITMQ_URL и DATABASE_URL (с учётом опциональных кавычек)
# Поддерживает форматы вида scheme://user:pass@host:port/path и scheme://user:pass@host/path
mapfile -t lines < <(
  awk -F'=' '
    /^[[:space:]]*(RABBITMQ_URL|DATABASE_URL)=/ {
      key = $1
      val = substr($0, length(key) + 2)
      quote = ""
      if (length(val) >= 2 && substr(val, 1, 1) == substr(val, length(val), 1) && (substr(val, 1, 1) == "\"" || substr(val, 1, 1) == "\x27")) {
        quote = substr(val, 1, 1)
        val = substr(val, 2, length(val) - 2)
      }
      scheme_pos = index(val, "://")
      if (scheme_pos > 0) {
        prefix = substr(val, 1, scheme_pos + 2)
        rest = substr(val, scheme_pos + 3)
        at_pos = index(rest, "@")
        if (at_pos > 0) {
          userinfo = substr(rest, 1, at_pos - 1)
          host_and_rest = substr(rest, at_pos)
          colon_pos = index(userinfo, ":")
          if (colon_pos > 0) {
            user = substr(userinfo, 1, colon_pos - 1)
            val = prefix user ":change-me" host_and_rest
          }
        }
      }
      print key "=" quote val quote
      next
    }
    { print }
  ' "$TEST_ENV_FILE"
)
printf '%s\n' "${lines[@]}" > "$TEST_ENV_FILE"

echo "created $TEST_ENV_FILE"
