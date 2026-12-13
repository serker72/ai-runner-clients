UV ?= uv
COMPOSE ?= docker compose
COMPOSE_FILE ?= docker-compose.yml
PYTEST_TARGETS ?= tests/unit

# services/ содержит независимые пакеты; mypy проверяет их вместе с libs/.
MYPY_TARGETS := $(wildcard libs services)

ENV_FILE ?= .env

# Контур интеграционных тестов: двухуровневая схема как у loc — инфраструктура
# в корневом .env.test, идентификация и секреты сервисов в services/*/.env.test.
# Оба уровня предоставляет тестовый стек ai-runner и ведутся вручную:
# ни одна цель Makefile эти файлы не перезаписывает.
TEST_ENV_FILE ?= .env.test
TG_TEST_ENV_FILE ?= services/tg_universal_bot/.env.test
WEB_TEST_ENV_FILE ?= services/web_chat_widget/.env.test
TEST_COMPOSE := $(COMPOSE) -f $(COMPOSE_FILE) --env-file $(TEST_ENV_FILE)

.PHONY: sync lint test test-integration test-integration-down \
	init-db init-db-test migrate-tg migrate-web migrate-up up-tg up-web down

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
	@[ -f "$(TEST_ENV_FILE)" ] || { echo "$(TEST_ENV_FILE) not found: create it manually"; exit 1; }
	@ENV_FILE="$(TEST_ENV_FILE)" bash scripts/init_db.sh

## Миграции только рабочего контура loc: параметры подключения берутся из .env.
## Тестовый контур (.env.test) мигрируется внутри test-integration, поэтому
## рабочая схема при прогоне интеграционных тестов не затрагивается.
migrate-tg:
	$(UV) run ai-migrate tg_universal_bot upgrade head

migrate-web:
	$(UV) run ai-migrate web_chat_widget upgrade head

## Миграции всех клиентских схем в отдельном контейнере (профиль migrate).
migrate-up:
	$(COMPOSE) -f $(COMPOSE_FILE) --profile migrate run --rm db_upgrade

up-tg:
	$(COMPOSE) -f $(COMPOSE_FILE) --profile tg up -d --build tg-universal-bot

up-web:
	$(COMPOSE) -f $(COMPOSE_FILE) --profile web up -d --build web-chat-widget

down:
	$(COMPOSE) -f $(COMPOSE_FILE) --profile tg --profile web --profile migrate down --remove-orphans

## Интеграционные тесты в контейнере (профиль test): init-db-test, затем
## `docker compose run` поднимает зависимости — db_upgrade (миграции tg_bot и
## web_widget) и web-chat-widget (healthcheck) — и запускает pytest внутри
## ai-runner-clients-test. env_file всех сервисов указывает на файлы .env.test
## (корневой + сервисные), поэтому рабочие .env контура loc не читаются.
## Стек гасится при выходе.
test-integration: init-db-test
	@set -e; \
	export ENV_FILE="$(TEST_ENV_FILE)" TG_ENV_FILE="$(TG_TEST_ENV_FILE)" WEB_ENV_FILE="$(WEB_TEST_ENV_FILE)"; \
	cleanup() { echo "stopping stack"; $(TEST_COMPOSE) --profile web --profile test down --remove-orphans >/dev/null 2>&1 || true; }; \
	trap cleanup EXIT INT TERM; \
	$(COMPOSE) --env-file "$(TEST_ENV_FILE)" --profile web --profile test run --rm --build ai-runner-clients-test

## Остановить тестовый стек (down --remove-orphans по .env.test).
test-integration-down:
	@if [ -f "$(TEST_ENV_FILE)" ]; then \
		ENV_FILE="$(TEST_ENV_FILE)" TG_ENV_FILE="$(TG_TEST_ENV_FILE)" WEB_ENV_FILE="$(WEB_TEST_ENV_FILE)" \
			$(TEST_COMPOSE) --profile web --profile test down --remove-orphans; \
	else \
		echo "$(TEST_ENV_FILE) not found, nothing to stop"; \
	fi
