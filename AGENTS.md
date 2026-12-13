# AGENTS.md — Инструкции для AI-ассистентов (`ai-runner-clients`)

## 1. Назначение и границы репозитория
`ai-runner-clients` — монорепозиторий клиентских сервисов (**Data Plane**), взаимодействующих с ядром `ai-runner` (**Control Plane**).
Актуальный поэтапный план разработки зафиксирован в `docs/design-plan.md` (Этап 1: `scripts/init_db.sh`, `libs/ai_runner_client` и `tg_universal_bot`; Этап 2: `web_chat_widget`).

**Жёсткие границы:**
- Клиентские сервисы взаимодействуют с `ai-runner` **строго по публичному контракту** (HTTP API с заголовком `X-API-Key` и RabbitMQ). Прямой доступ к БД `ai-runner` запрещён.
- Сервисы внутри `services/*` **независимы друг от друга**: запрещены перекрёстные импорты между сервисами. Общий код размещается только в `libs/ai_runner_client`.
- Секреты и инфраструктура живут в `.env`; бизнес- и UX-настройки описываются Pydantic v2 моделями, регистрируются в `ai-runner` при старте и обновляются через SQLAdmin (hot-reload).

---

## 2. Окружение и `uv` workspace
Репозиторий инициализирован как виртуальный `uv` workspace на **Python 3.13** с единым корневым `.venv`.

- **Не запускай `uv init`** повторно и **не создавай отдельные `.venv`** внутри `libs/` или `services/`.
- Корневой `pyproject.toml` имеет `[tool.uv] package = false` и `[tool.uv.workspace] members = ["libs/*", "services/*"]`. В корень добавляются только общие настройки инструментов (`ruff`, `mypy`, `pytest`) и dev-зависимости (`[dependency-groups] dev`).
- Каждый пакет в `libs/*` и `services/*`:
  - использует `requires-python = ">=3.13"` и `build-backend = "hatchling.build"`;
  - ссылается на SDK через `[tool.uv.sources] ai-runner-client = { workspace = true }`.
- Соответствие имён пакетов и модулей:
  - `ai-runner-client` -> `ai_runner_client`
  - `tg-universal-bot` -> `tg_universal_bot`
  - `web-chat-widget` -> `web_chat_widget`
- Синхронизация окружения локально: `uv sync --all-packages`. Файл `uv.lock` коммитится в Git; `.venv/`, `**/.env` и `env/*.env` остаются в `.gitignore`.

---

## 3. Структура репозитория
```text
ai-runner-clients/
├── pyproject.toml                       # Виртуальный uv workspace + ruff / mypy / pytest
├── uv.lock
├── Makefile                             # sync, lint, test, init-db, migrate-*, up-tg, up-web, down
├── docker-compose.yml                   # Внешняя сеть runner_mesh (AI_RUNNER_DOCKER_NETWORK), x-logging, профили tg/web
├── .env.example                         # Только общая инфраструктура
├── scripts/init_db.sh                   # Идемпотентное создание роли и БД ai_runner_clients
├── docs/design-plan.md                  # Источник истины по этапам и требованиям
├── libs/ai_runner_client/               # Общий SDK, BaseClientEnvSettings, JSON-логи, ai-migrate
├── services/tg_universal_bot/           # Telegram-бот (схема БД tg_bot)
├── services/web_chat_widget/            # Веб-виджет чата (схема БД web_widget, bridges/)
└── tests/unit/                          # Быстрые unit-тесты без внешних Postgres/RabbitMQ
```

---

## 4. Архитектурные инварианты

### 4.1. PostgreSQL, инициализация БД и параметризованный Alembic (`ai-migrate`)
- Все сервисы подключаются к одной БД `ai_runner_clients`, но строго изолированы по **PostgreSQL-схемам** (`tg_bot`, `web_widget` и т.д.).
- Подготовка роли и БД `ai_runner_clients` в существующем PostgreSQL ядра выполняется идемпотентным скриптом `scripts/init_db.sh` (`make init-db`) без зашитых в код паролей.
- Базовый класс моделей каждого сервиса создаётся через `make_schema_base("<schema>")` из `ai_runner_client.db.base` с единым `NAMING_CONVENTION` (`ix_`, `uq_`, `ck_`, `fk_`, `pk_`).
- **Не копируй `alembic.ini`, `env.py` и `script.py.mako` в сервисы.** Единственный комплект шаблонов Alembic лежит в `libs/ai_runner_client/src/ai_runner_client/db/template/` и запускается консольной командой `ai-migrate <service_package> <cmd>`.
- Внутри сервиса хранятся только `models.py` (или пакет `models/`, реэкспортирующий `Base` и все таблицы) и папка `migrations/` с файлами ревизий.
- `env.py` всегда выполняет `CREATE SCHEMA IF NOT EXISTS "<schema>"`, изолирует `autogenerate` через `include_name` (пропускает только свою схему) и хранит таблицу версий внутри схемы (`version_table_schema=schema`).
- При сборке `ai-runner-client` файл `db/template/script.py.mako` обязан попадать в wheel (проверяй упаковку `hatchling`).

### 4.2. Двухуровневая конфигурация `.env`
- **Уровень 1 (корневой `.env`):** только общая инфраструктура (`PROJECT_NAME`, `PROJECT_ENVIRONMENT`, `AI_RUNNER_DOCKER_NETWORK`, `AI_RUNNER_BASE_URL`, `AI_RUNNER_API_KEY`, `RABBITMQ_URL`, `RABBITMQ_ESCALATION_EXCHANGE`, `DATABASE_URL`, `WEB_WIDGET_PORT`, `LOG_LEVEL`, `APP_LOG_FORMAT`).
- **Уровень 2 (`services/<service>/.env`):** идентификация (`SERVICE_CODE`, `DISPLAY_NAME`), сервисные секреты (`TELEGRAM_BOT_TOKEN`, `OPERATOR_TG_BOT_TOKEN`) и опциональные переопределения корневых переменных.
- Настройки сервисов наследуют `BaseClientEnvSettings` (`extra="ignore"`), переопределяя `env_file=(".env", "services/<service>/.env")`. Все секреты и URL с паролями типизируются как `pydantic.SecretStr`.
- CLI `ai-migrate` вызывает `load_dotenv(override=False)` до чтения `DATABASE_URL`, сохраняя приоритет переменных окружения контейнера.

### 4.3. Контракт с `ai-runner` (HTTP и RabbitMQ)
- **HTTP API (`X-API-Key`):**
  - `POST /api/v1/clients/register` — саморегистрация при старте (JSON Schema + default config).
  - `GET /api/v1/clients/{service_code}/config` — чтение актуального конфига.
  - `POST /api/v1/agents/{agent_name}/run` — вызов агента с `session_id` и `client_context`.
  - `POST /api/v1/sessions/{session_id}/release` — возврат сессии от оператора к ИИ.
- **Hot-reload конфига (`DynamicConfigManager`):** `topic`-exchange `clients.config_updated` (`durable=True`), эксклюзивная `auto_delete=True` очередь с `routing_key = service_code`. При невалидном обновлении сохраняется предыдущий валидный конфиг.
- **Эскалации (`EscalationConsumer`):** `topic`-exchange `support.escalations` (`durable=True`), персональная durable-очередь `support.escalation.{service_code}` (`auto_delete=False`, `prefetch_count=1`, `routing_key = service_code`). Битый JSON — `nack(requeue=False)`; ошибка обработчика — `nack(requeue=True)`.

### 4.4. Идемпотентность (*at-least-once*) и Telegram-мост
- Повторные доставки из RabbitMQ (и будущего Outbox в `ai-runner`) являются штатным сценарием:
  - `DynamicConfigManager` игнорирует уведомления с устаревшей `config_version` (если не изменился `is_active`).
  - В `tg_bot.user_sessions` и `web_widget.chat_sessions` хранится `last_escalation_id`. До вызова Telegram API / `bridge.open_ticket` проверяется `last_escalation_id is not None and last_escalation_id >= event.escalation_id`: дубликат логируется (`INFO`) и подтверждается (`ack`) без создания нового топика и карточки.
  - При `release` сбрасываются `is_escalated` и `topic_id`/`external_thread_id`, но `last_escalation_id` **сохраняется**.
- **Изоляция Telegram Bot API:** `tg_universal_bot` (`TELEGRAM_BOT_TOKEN`) и `web_chat_widget` (`OPERATOR_TG_BOT_TOKEN`) используют разные бот-токены для работы в общей супергруппе операторов (исключает `TelegramConflictError`). Каждый сервис обрабатывает сообщения только в топиках, найденных в своей таблице БД, и молча игнорирует чужие.
- **`web_chat_widget`:** взаимодействие с оператором инкапсулируется за `Protocol OperatorBridge` (`bridges/base.py`); в БД хранятся транспортно-нейтральные поля `bridge_type` и `external_thread_id`; фронтенд виджета — чистый Vanilla JS + Shadow DOM без Node.js и сборщиков.

### 4.5. Наблюдаемость и логи (Alloy -> Loki)
- Alloy ядра `ai-runner` собирает логи всех контейнеров в сети `runner_mesh` и парсит JSON.
- Все сервисы настраивают логирование через `ai_runner_client.logging.configure_logging(...)` с поддержкой `LOG_LEVEL` и `APP_LOG_FORMAT=json|text`.
- В JSON-записях обязательно присутствует поле `level` и при наличии контекста — `service_code`, `session_id`, `agent`, `escalation_id`, `correlation_id`.

---

## 5. Docker и типовые команды
- `Dockerfile` каждого сервиса строится из корня репозитория (`context: .`) на образе `python:3.13-slim`, запускается от non-root пользователя (`uid 10001`) и устанавливает только свой пакет:
  - `uv sync --frozen --no-dev --package tg-universal-bot`
  - `uv sync --frozen --no-dev --package web-chat-widget`
- В `docker-compose.yml`:
  - `name: ${PROJECT_NAME:-ai-runner-clients}-${PROJECT_ENVIRONMENT:-loc}`;
  - `x-logging` (`driver: local`, `max-size: 20m`, `max-file: 5`) и `restart: unless-stopped`;
  - внешняя сеть `runner_mesh` с `name: ${AI_RUNNER_DOCKER_NETWORK:-ai-runner-loc_runner_mesh}`;
  - профили `["tg"]` / `["web"]`, каскад `env_file: [".env", "services/<service>/.env"]`, проброс порта виджета только на `127.0.0.1:${WEB_WIDGET_PORT:-8080}:8080`;
  - entrypoint контейнера применяет миграции своего сервиса перед стартом процесса.

Основные команды:
```bash
make sync                                                    # uv sync --all-packages
make init-db                                                 # Идемпотентное создание роли и БД ai_runner_clients
make lint                                                    # ruff check, ruff format --check, mypy libs services
make test                                                    # uv run pytest tests/unit
uv run ai-migrate tg_universal_bot revision -m "message"     # новая миграция схемы tg_bot
uv run ai-migrate tg_universal_bot upgrade head              # применить миграции tg_bot
uv run ai-migrate web_chat_widget upgrade head               # применить миграции web_widget
```

---

## 6. Стандарты кода и критерии завершения задачи
- Полная асинхронность I/O (`httpx.AsyncClient`, `aio-pika`, `sqlalchemy.ext.asyncio` + `psycopg[binary]` (`postgresql+psycopg://`), `aiogram 3`, `FastAPI`). Не блокируй event loop синхронными вызовами.
- Строгая типизация (совместимость с `mypy` без необоснованных `# type: ignore`), современный синтаксис Python 3.13 (`X | Y`, встроенные дженерики).
- Никогда не логируй значения `SecretStr`, токены ботов, `AI_RUNNER_API_KEY` и пароли из `DATABASE_URL`/`RABBITMQ_URL`.
- Unit-тесты в `tests/unit/` должны быть полностью изолированы от внешних сервисов (моки/фейки для HTTP, AMQP, Telegram API и БД) и проходить локально без поднятого Docker-стека.
- Перед отчётом о завершении любой задачи обязательно прогони `make lint` и `make test` (плюс `bash -n scripts/init_db.sh`, если менялся скрипт) и зафиксируй фактический результат проверок. Не меняй и не коммить файлы `.env`.