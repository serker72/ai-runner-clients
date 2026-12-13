UV ?= uv
COMPOSE ?= docker compose
COMPOSE_FILE ?= docker-compose.yml
PYTEST_TARGETS ?= tests/unit

# services/ содержит независимые пакеты; mypy проверяет их вместе с libs/.
MYPY_TARGETS := $(wildcard libs services)

ENV_FILE ?= .env

# Контур интеграционных тестов: параметры подключения берутся из .env.test,
# инфраструктуру предоставляет тестовый стек ai-runner.
TEST_ENV_FILE ?= .env.test
TEST_COMPOSE := $(COMPOSE) -f $(COMPOSE_FILE) --env-file $(TEST_ENV_FILE)

.PHONY: sync lint test env-test test-integration test-integration-down \
	init-db init-db-test migrate-tg up-tg down

sync:
	$(UV) sync --all-packages

lint:
	$(UV) run ruff check .
	$(UV) run ruff format --check .
	$(UV) run mypy $(MYPY_TARGETS)

## Unit-тесты на хосте: без внешних Postgres/RabbitMQ/Docker.
test:
	$(UV) run pytest $(PYTEST_TARGETS)

init-db:
	bash scripts/init_db.sh

init-db-test:
	@ENV_FILE="$(TEST_ENV_FILE)" bash scripts/init_db.sh

migrate-tg:
	$(UV) run ai-migrate tg_universal_bot upgrade head

up-tg:
	$(COMPOSE) -f $(COMPOSE_FILE) --profile tg up -d --build tg-universal-bot

down:
	$(COMPOSE) -f $(COMPOSE_FILE) --profile tg down --remove-orphans

## Создать .env.test из .env с подменой контура и паролей на change-me (FORCE=1 — перезаписать).
env-test:
	@FORCE="$${FORCE:-0}" bash scripts/make_env_test.sh "$(ENV_FILE)" "$(TEST_ENV_FILE)"

## Применить миграции по .env.test и прогнать tests/integration; стек останавливается при выходе.
test-integration: env-test
	@set -e; \
	cleanup() { echo "stopping stack"; $(TEST_COMPOSE) down -v --remove-orphans >/dev/null 2>&1 || true; }; \
	trap cleanup EXIT INT TERM; \
	set -a; . "./$(TEST_ENV_FILE)"; set +a; \
	echo "applying tg_bot migrations to the test database"; \
	$(UV) run ai-migrate tg_universal_bot upgrade head; \
	if ls tests/integration/test_*.py >/dev/null 2>&1; then \
		$(UV) run pytest tests/integration -q; \
	else \
		echo "tests/integration/test_*.py not found, nothing to run"; \
	fi

## Остановить тестовый стек (down -v --remove-orphans по .env.test).
test-integration-down:
	@if [ -f "$(TEST_ENV_FILE)" ]; then \
		$(TEST_COMPOSE) down -v --remove-orphans; \
	else \
		echo "$(TEST_ENV_FILE) not found, nothing to stop"; \
	fi
