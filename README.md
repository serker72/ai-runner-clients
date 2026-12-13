# ai-runner-clients

Монорепозиторий клиентских сервисов (**Data Plane**), которые взаимодействуют с ядром
`ai-runner` (**Control Plane**) строго по публичному контракту: HTTP API с заголовком
`X-API-Key` и RabbitMQ. Прямой доступ к БД `ai-runner` запрещён.

## Структура

```text
libs/ai_runner_client/   # Общий SDK: настройки, JSON-логи, HTTP-клиент,
                         # hot-reload конфига, консьюмер эскалаций, БД и раннер ai-migrate
services/tg_universal_bot/
                         # Telegram-бот: aiogram-роутер, сессии в схеме tg_bot,
                         # топики операторов и идемпотентная обработка эскалаций
scripts/init_db.sh       # Идемпотентное создание роли и БД ai_runner_clients (make init-db)
tests/unit/              # Быстрые unit-тесты без внешних Postgres/RabbitMQ
tests/integration/       # Интеграционные тесты на изолированном стеке (make test-integration)
docker-compose.yml       # Профили tg / web / test, внешняя сеть runner_mesh, x-logging
docs/design-plan.md      # Источник истины по этапам разработки
```

## Быстрый старт

```bash
uv sync --all-packages   # единое корневое .venv (Python 3.13)
cp .env.example .env     # заполните секреты
make init-db             # роль + БД ai_runner_clients в PostgreSQL ядра
make lint                # ruff check + ruff format --check + mypy
make test                # pytest tests/unit
```

## Конфигурация

- **Уровень 1 — корневой `.env`:** общая инфраструктура (`AI_RUNNER_BASE_URL`, `AI_RUNNER_API_KEY`,
  `RABBITMQ_URL`, `DATABASE_URL`, `LOG_LEVEL`, `APP_LOG_FORMAT` и параметры Docker Compose).
  Шаблон — `.env.example`.
- **Уровень 2 — `services/<service>/.env`:** идентификация сервиса (`SERVICE_CODE`, `DISPLAY_NAME`),
  сервисные секреты и опциональное переопределение переменных первого уровня.
- Переменные окружения процесса имеют приоритет над файлами `.env` (в том числе для `ai-migrate`,
  где используется `load_dotenv(override=False)`).
- Бизнес- и UX-настройки живут в Pydantic-моделях, регистрируются в `ai-runner` при старте
  и редактируются через SQLAdmin (hot-reload).

## База данных и миграции

Все клиентские сервисы используют одну БД `ai_runner_clients`, но изолированы по PostgreSQL-схемам
(`tg_bot`, `web_widget`, ...). Роль и БД создаёт идемпотентный скрипт:

```bash
make init-db
# эквивалент: ./scripts/init_db.sh
# переопределения: AI_RUNNER_POSTGRES_CONTAINER, POSTGRES_SUPERUSER, DATABASE_URL, ENV_FILE
```

Пароли в скрипте не хранятся — они разбираются из `DATABASE_URL`. При **чистой** инициализации нового
сервера PostgreSQL можно дополнительно перечислить `ai_runner_clients` в `POSTGRES_MULTIPLE_DATABASES`
ядра `ai-runner`; на уже работающем стенде достаточно `make init-db`.

Шаблоны Alembic (`env.py`, `script.py.mako`) живут в единственном экземпляре внутри SDK
(`libs/ai_runner_client/src/ai_runner_client/db/template/`). В сервисах — только `models.py`
и каталог `migrations/` с ревизиями:

```bash
```bash
uv run ai-migrate <service_package> revision -m "message"   # новая ревизия
uv run ai-migrate <service_package> upgrade head            # применить миграции
make migrate-tg                                             # миграции схемы tg_bot
```

## Docker Compose

Единый `docker-compose.yml` описывает все профили, имя проекта — `${PROJECT_NAME}-${PROJECT_ENVIRONMENT}`
(например, `ai-runner-clients-loc`), логи — через `x-logging: &default-logging` (`driver: local`),
сеть `runner_mesh` подключается как внешняя (`ai-runner-${PROJECT_ENVIRONMENT}_runner_mesh`).

```bash
make up-tg   # профиль tg: сборка образа + миграции в entrypoint + запуск бота
make down    # остановить профиль tg
```

`tg-universal-bot` читает каскад `.env` → `services/tg_universal_bot/.env`, применяет
`ai-migrate tg_universal_bot upgrade head` перед стартом и публикует JSON-логи в stdout.

## Тесты

```bash
make test   # unit-тесты на хосте: без Postgres, RabbitMQ и Docker
```

Unit-тесты (`tests/unit/`) работают на фейках Telegram-шлюза, репозитория и HTTP-клиента
`ai-runner`, поэтому не требуют внешней инфраструктуры.

### Интеграционные тесты (`tests/integration/`)

Интеграционные тесты не поднимают собственную инфраструктуру: они работают с тестовым стеком
`ai-runner`, параметры подключения берутся из `.env.test` (проект `ai-runner-clients-test`).

```bash
make env-test                # создать .env.test из .env (FORCE=1 — перезаписать)
make test-integration        # применить миграции tg_bot и прогнать tests/integration
make test-integration-down   # остановить стек (down -v --remove-orphans)
```

- `.env.test` генерируется из `.env` **без** реальных ключей внешних API: секреты
  (`AI_RUNNER_API_KEY`, `TELEGRAM_BOT_TOKEN`, `DATABASE_URL`, `RABBITMQ_URL`) заменяются
  тестовыми заглушками; актуальные параметры тестового стенда правятся в `.env.test` вручную.
  Существующий `.env.test` не перезаписывается без `FORCE=1`.
- `.env.test` в `.gitignore`.
- `test-integration` останавливает стек проекта при любом выходе (в том числе при падении тестов);
  отсутствие `tests/integration/test_*.py` не считается ошибкой.
```

## Наблюдаемость

`ai_runner_client.logging.configure_logging()` пишет JSON-логи в stdout (`APP_LOG_FORMAT=json`)
с полями `level`, `service_code` и контекстом `session_id`, `agent`, `escalation_id`,
`correlation_id` — формат совместим с `loki.process "json"` в Alloy ядра.
