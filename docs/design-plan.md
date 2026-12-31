# Задача: Создание репозитория `ai-runner-clients` (SDK `ai_runner_client`, параметризованный Alembic, `tg_universal_bot` и `web_chat_widget`)

## Текущее состояние репозитория (выполнено вручную)
Перед началом работы в репозитории уже сделана базовая инициализация:
- Выполнены `uv init --python python3.13 .` и `uv venv` — корневое виртуальное окружение `.venv` на Python 3.13 уже создано и подключено в IDE.
- Сгенерированная корневая папка `src/` удалена.
- Корневой `pyproject.toml` уже переведён в виртуальный `uv` workspace (`requires-python = ">=3.13"`, `[tool.uv] package = false`, `[tool.uv.workspace] members = ["libs/*", "services/*"]`, базовая группа `[dependency-groups] dev`).

**Правила работы с окружением для AI-ассистента:**
- Не запускай повторно `uv init` и не создавай отдельные `.venv` внутри `libs/` или `services/`.
- В корневой `pyproject.toml` добавляй только секции настроек (`[tool.ruff]`, `[tool.mypy]`, `[tool.pytest.ini_options]`) и при необходимости дополнительные dev-зависимости.
- Все пакеты workspace должны использовать `requires-python = ">=3.13"`, `build-backend = "hatchling.build"` и явную ссылку `[tool.uv.sources] ai-runner-client = { workspace = true }`.
- После создания пакетов установи всё в существующее корневое `.venv` командой `uv sync --all-packages` (файл `uv.lock` коммитится в Git, `.venv/` остаётся в `.gitignore`).

---

## Контекст и ключевые архитектурные решения
`ai-runner-clients` — отдельный репозиторий клиентских сервисов (Data Plane), взаимодействующих с ядром `ai-runner` (Control Plane) строго по публичному контракту (HTTP API с `X-API-Key` + RabbitMQ), без прямого доступа к базе данных `ai-runner`.

1. **Единый SDK (`libs/ai_runner_client`):** инкапсулирует базовые настройки окружения (`BaseClientEnvSettings`), структурированное JSON-логирование под Alloy/Loki, HTTP-вызовы к `ai-runner`, саморегистрацию схемы конфига (`POST /api/v1/clients/register`), hot-reload конфига через `topic`-exchange `clients.config_updated`, чтение тикетов из `topic`-exchange `support.escalations` (персональная durable-очередь `support.escalation.{service_code}`) и общую инфраструктуру работы с PostgreSQL и миграциями.
2. **Одна БД PostgreSQL `ai_runner_clients` + изолированные схемы + единый раннер `ai-migrate`:**
   - Каждый сервис хранит данные в своей PostgreSQL-схеме (`tg_bot`, `web_widget` и т.д.) и ведёт собственную таблицу версий `<schema>.alembic_version`.
   - Шаблонные файлы Alembic (`env.py`, `script.py.mako`) лежат в одном экземпляре внутри `libs/ai_runner_client/src/ai_runner_client/db/template/`. В сервисах нет `alembic.ini` и `env.py` — только `models.py` и папка `migrations/` с файлами ревизий.
   - Создание отдельной роли и базы `ai_runner_clients` в существующем PostgreSQL ядра автоматизировано идемпотентным скриптом `scripts/init_db.sh` (`make init-db`).
3. **Двухуровневая схема `.env` + бизнес-конфиг в SQLAdmin:**
   - Корневой `.env` хранит общую инфраструктуру (`PROJECT_NAME`, `PROJECT_ENVIRONMENT`, `AI_RUNNER_DOCKER_NETWORK`, `AI_RUNNER_BASE_URL`, `AI_RUNNER_API_KEY`, `RABBITMQ_URL`, `RABBITMQ_ESCALATION_EXCHANGE`, `DATABASE_URL`, `WEB_WIDGET_PORT`, `LOG_LEVEL`, `APP_LOG_FORMAT`).
   - Локальный `.env` в каталоге сервиса хранит идентификацию (`SERVICE_CODE`, `DISPLAY_NAME`) и секреты конкретного сервиса (и при необходимости переопределяет инфраструктурные параметры).
   - Бизнес- и UX-настройки описываются Pydantic-моделями, регистрируются в `ai-runner` при старте и редактируются в SQLAdmin на лету.
4. **Интеграция с Docker-сетью и наблюдаемостью `ai-runner`:**
   - Контейнеры подключаются к внешней сети `runner_mesh`, чьё фактическое имя задаётся через `${AI_RUNNER_DOCKER_NETWORK:-ai-runner-loc_runner_mesh}` (изоляция `loc` / `test` / `prod` стеков без правок `docker-compose.yml`).
   - Alloy ядра обнаруживает контейнеры по сети `runner_mesh` и парсит JSON-логи; все клиентские сервисы по умолчанию пишут JSON-логи (`APP_LOG_FORMAT=json`) с полями `level`, `service_code`, `session_id`, `agent`, `escalation_id`, `correlation_id`.
5. **Идемпотентность при доставке *at-least-once*:**
   - Повторные доставки из RabbitMQ (и будущего Transactional Outbox в P10) не должны создавать дублирующие Forum Topics или карточки тикетов.
   - В `clients.config_updated` дедупликация выполняется по `config_version`; в `support.escalations` оба клиентских сервиса хранят `last_escalation_id` и игнорируют повторные события с `escalation_id <= last_escalation_id`.
6. **Поэтапная реализация:**
   - **Этап 1:** донастройка корня workspace, `scripts/init_db.sh`, библиотека `libs/ai_runner_client` (включая `BaseClientEnvSettings`, `logging.py` и `ai-migrate`) и `services/tg_universal_bot`.
   - **Этап 2:** `services/web_chat_widget` с расширяемым интерфейсом `OperatorBridge` (на старте — доставка в супергруппу Telegram с Forum Topics, с заделом под будущее подключение CRM без изменения схемы БД и роутов виджета).

---

## Шаг 1. Структура репозитория и конфигурация workspace
Дополни корневой `pyproject.toml` конфигурациями `ruff`, `mypy`, `pytest` (`asyncio_mode = "auto"`), проверь `.gitignore` (должны присутствовать `.venv/`, `**/.env`, `env/*.env`) и разверни следующую структуру:

```text
ai-runner-clients/
├── pyproject.toml                       # Уже создан (виртуальный workspace); добавить ruff, mypy, pytest
├── uv.lock                              # Генерируется через uv sync --all-packages, коммитится в Git
├── .python-version                      # 3.13 (уже создан)
├── Makefile                             # sync, lint, test, init-db, migrate-*, up-tg, up-web, down
├── docker-compose.yml                   # Внешняя сеть runner_mesh (AI_RUNNER_DOCKER_NETWORK), x-logging, профили tg/web
├── .gitignore                           # Включая .venv/, **/.env, env/*.env
├── .env.example                         # Только общая инфраструктура (PROJECT_*, AI_RUNNER_*, RABBITMQ_*, DATABASE_URL, LOG_*)
├── scripts/
│   └── init_db.sh                       # Идемпотентное создание роли и БД ai_runner_clients в Postgres ядра
├── libs/
│   └── ai_runner_client/
│       ├── pyproject.toml               # hatchling, requires-python >=3.13, [project.scripts] ai-migrate
│       └── src/ai_runner_client/
│           ├── __init__.py
│           ├── settings.py              # BaseClientEnvSettings (extra="ignore", env_file=".env")
│           ├── logging.py               # JSON/text логирование, совместимое с Alloy -> Loki
│           ├── schemas.py               # RunRequest, RunResponse, ClientConfigResponse, EscalationEvent
│           ├── http_client.py           # Async-клиент (httpx) с ретраями и X-API-Key
│           ├── config_manager.py        # Саморегистрация + кэш конфига + hot-reload (aio-pika)
│           ├── escalation_consumer.py   # Подписчик на topic-exchange support.escalations
│           └── db/
│               ├── __init__.py
│               ├── base.py              # make_schema_base(schema), NAMING_CONVENTION, create_session_factory
│               ├── cli.py               # Консольная утилита ai-migrate <service> <cmd> (с load_dotenv)
│               └── template/            # Единственный комплект шаблонов Alembic на весь репо
│                   ├── env.py           # Читает target_metadata, schema, database_url из config.attributes
│                   └── script.py.mako
├── services/
│   ├── tg_universal_bot/
│   │   ├── pyproject.toml               # hatchling, [tool.uv.sources] ai-runner-client = { workspace = true }
│   │   ├── Dockerfile                   # python:3.13-slim, context: ., uv sync --frozen --no-dev --package tg-universal-bot
│   │   ├── .env.example                 # SERVICE_CODE, DISPLAY_NAME, TELEGRAM_BOT_TOKEN
│   │   └── src/tg_universal_bot/
│   │       ├── main.py                  # Точка входа, настройка логов, запуск бота и фоновых консьюмеров
│   │       ├── env_settings.py          # Наследует BaseClientEnvSettings, env_file=(".env", "services/tg_universal_bot/.env")
│   │       ├── bot_config.py            # Pydantic-модель TelegramBotConfig (уходит в SQLAdmin)
│   │       ├── models.py                # Base = make_schema_base("tg_bot"), таблица user_sessions (с last_escalation_id)
│   │       ├── repository.py            # Async CRUD-операции поверх SQLAlchemy AsyncSession
│   │       ├── migrations/              # Только файлы ревизий схемы tg_bot
│   │       ├── formatting.py            # Разбивка сообщений > 4096 символов, безопасный Markdown fallback
│   │       └── handlers/
│   │           ├── user.py              # /start, /switch, диалог с ИИ и пересылка в топик при ESCALATED
│   │           └── operator.py          # Ответы оператора в топике + кнопка «Вернуть диалог боту»
│   └── web_chat_widget/
│       ├── pyproject.toml               # hatchling, [tool.uv.sources] ai-runner-client = { workspace = true }
│       ├── Dockerfile                   # python:3.13-slim, context: ., uv sync --frozen --no-dev --package web-chat-widget
│       ├── .env.example                 # SERVICE_CODE, DISPLAY_NAME, OPERATOR_TG_BOT_TOKEN
│       └── src/web_chat_widget/
│           ├── main.py                  # FastAPI app, lifespan (logging, ConfigManager, EscalationConsumer, Bridge)
│           ├── env_settings.py          # Наследует BaseClientEnvSettings, env_file=(".env", "services/web_chat_widget/.env")
│           ├── widget_config.py         # WebWidgetConfig (CORS, тема, тексты, секции telegram_bridge / crm_bridge)
│           ├── models.py                # Base = make_schema_base("web_widget"), chat_sessions (с last_escalation_id) и chat_messages
│           ├── repository.py            # Async CRUD для сессий, привязок моста и истории переписки
│           ├── migrations/              # Только файлы ревизий схемы web_widget
│           ├── connection_manager.py    # Реестр активных WebSocket-подключений по session_id
│           ├── routes.py                # WS /ws/chat, GET /widget/config, GET /widget.js, GET /demo, GET /health
│           ├── bridges/
│           │   ├── __init__.py          # Фабрика create_operator_bridge(...)
│           │   ├── base.py              # Protocol OperatorBridge
│           │   └── telegram_forum.py    # Реализация моста через супергруппу Telegram с Forum Topics
│           └── static/
│               ├── widget.js            # Встраиваемый Vanilla JS (Shadow DOM + WebSocket + localStorage session_id)
│               └── demo.html            # Локальная тестовая страница для проверки виджета
└── tests/
    └── unit/
        ├── test_settings.py
        ├── test_logging.py
        ├── test_http_client.py
        ├── test_config_manager.py
        ├── test_escalation_consumer.py
        ├── test_db_migrate.py
        ├── test_tg_bot_handlers.py
        └── test_web_widget.py
```

---

## Шаг 2. Библиотека `libs/ai_runner_client`

### 2.1. Базовые настройки окружения (`settings.py`)
Реализуй `BaseClientEnvSettings(BaseSettings)` поверх `pydantic-settings`:
- Поля общей инфраструктуры:
  - `ai_runner_base_url: str` (`AI_RUNNER_BASE_URL`, например `http://ai-runner:8000`)
  - `ai_runner_api_key: SecretStr` (`AI_RUNNER_API_KEY`)
  - `rabbitmq_url: SecretStr` (`RABBITMQ_URL`)
  - `rabbitmq_escalation_exchange: str = "support.escalations"` (`RABBITMQ_ESCALATION_EXCHANGE`)
  - `database_url: SecretStr` (`DATABASE_URL`, например `postgresql+psycopg://clients_user:change-me@postgres:5432/ai_runner_clients`)
  - `log_level: str = "INFO"` (`LOG_LEVEL`)
  - `app_log_format: Literal["json", "text"] = "json"` (`APP_LOG_FORMAT`)
- Обязательная конфигурация модели:
  ```python
  model_config = SettingsConfigDict(
      env_file=".env",
      env_file_encoding="utf-8",
      extra="ignore",
  )
  ```
- В корневом `.env.example` размести переменные общей инфраструктуры и Docker Compose:
  `PROJECT_NAME`, `PROJECT_ENVIRONMENT`, `AI_RUNNER_DOCKER_NETWORK`, `AI_RUNNER_BASE_URL`, `AI_RUNNER_API_KEY`, `RABBITMQ_URL`, `RABBITMQ_ESCALATION_EXCHANGE`, `DATABASE_URL`, `WEB_WIDGET_PORT`, `LOG_LEVEL`, `APP_LOG_FORMAT` (плюс опциональные параметры для `scripts/init_db.sh`: `AI_RUNNER_POSTGRES_CONTAINER`, `POSTGRES_SUPERUSER`).

### 2.2. Структурированное логирование (`logging.py`)
Реализуй функцию `configure_logging(level: str = "INFO", log_format: Literal["json", "text"] = "json", service_code: str | None = None) -> None`:
- При `log_format == "json"` форматирует каждую запись в однострочный JSON в `stdout` со стандартными полями, ожидаемыми `observ/alloy/config.alloy` в `ai-runner`:
  - `timestamp` (ISO 8601 UTC), `level` (верхний или нижний регистр консистентно, например `"INFO"`/`"ERROR"`), `logger`, `message`;
  - автоматическое добавление `service_code` (если задан) и произвольных контекстных полей из `extra`: `session_id`, `agent`, `escalation_id`, `correlation_id`;
  - сериализация `exc_info` при исключениях.
- При `log_format == "text"` выводит читаемый текстовый формат для локальной отладки.
- Запрещено логировать значения `SecretStr`, токены ботов, `AI_RUNNER_API_KEY` и пароли из `DATABASE_URL`/`RABBITMQ_URL`.

### 2.3. Схемы (`schemas.py`) и HTTP-клиент (`http_client.py`)
Опиши Pydantic v2 модели:
- `RunRequest`, `RunResponse` (`agent`, `output`, `session_status`, `escalated`).
- `ClientConfigResponse` (`service_code`, `display_name`, `config`, `config_version`, `is_active`).
- `SessionStatusResponse` (`session_id`, `status`).
- `EscalationEvent`:
  - `escalation_id: int`
  - `session_id: str`
  - `service_code: str`
  - `agent_name: str`
  - `urgency: str`
  - `reason: str`
  - `summary: str | None = None`
  - `client_context: dict[str, Any] | None = None`
  - `escalated_at: datetime`

Реализуй `AiRunnerClient` поверх `httpx.AsyncClient` с заголовком `X-API-Key` и настраиваемыми таймаутами/ретраями (на 502/503/504 и сетевые ошибки):
- `register_client(service_code: str, display_name: str, config_model: type[BaseModel]) -> ClientConfigResponse` -> `POST /api/v1/clients/register` с `config_schema = config_model.model_json_schema()` и `default_config = config_model().model_dump()`.
- `get_client_config(service_code: str) -> ClientConfigResponse` -> `GET /api/v1/clients/{service_code}/config`.
- `run_agent(agent_id: int, prompt: str, session_id: str, client_context: dict[str, Any] | None = None) -> RunResponse` -> `POST /api/v1/agents/{agent_id}/run` (актуализировано в Шаге 11; изначально контракт был по `agent_name`).
- `release_session(session_id: str) -> SessionStatusResponse` -> `POST /api/v1/sessions/{session_id}/release`.

### 2.4. Менеджер конфига и hot-reload (`config_manager.py`)
Реализуй generic-класс `DynamicConfigManager[T: BaseModel]`:
- При `start()`:
  1. Вызывает `client.register_client(...)` (с экспоненциальным backoff на случай, если `ai-runner` ещё поднимается).
  2. Валидирует `response.config` в экземпляр `T`, сохраняет `current_config: T`, `is_active: bool`, `config_version: int`.
  3. Запускает фоновую задачу (`aio-pika`): объявляет `topic`-exchange `clients.config_updated` (`durable=True`), создаёт эксклюзивную `auto_delete=True` очередь и привязывает её с `routing_key = service_code`.
- При получении сообщения `client.config_updated`:
  - если `msg.config_version > self.config_version` или изменился `is_active` — запрашивает `client.get_client_config(service_code)`, валидирует новый конфиг в `T` и атомарно обновляет `current_config` и `is_active`;
  - при ошибке валидации логирует ошибку и продолжает работу на предыдущей валидной версии конфига.
- При `stop()`: корректно отменяет фоновую задачу и закрывает AMQP-соединение.

### 2.5. Консьюмер эскалаций (`escalation_consumer.py`)
Реализуй `EscalationConsumer` поверх `aio-pika`:
- При старте:
  1. Объявляй `topic`-exchange `escalation_exchange` (по умолчанию `"support.escalations"`, `durable=True`).
  2. Объявляй персональную постоянную очередь `f"support.escalation.{service_code}"` (`durable=True`, `auto_delete=False`) с `prefetch_count=1`, чтобы тикеты сохранялись при перезапуске контейнера клиента.
  3. Привязывай (`bind`) эту очередь к `escalation_exchange` с `routing_key = service_code`.
- Десериализует входящий JSON в `EscalationEvent` и вызывает async-callback `on_escalation(event: EscalationEvent)`.
- При успешной обработке делает `ack`; при ошибке в callback логирует исключение и делает `nack(requeue=True)`; битый JSON отклоняет с `nack(requeue=False)` и логированием, чтобы не зацикливать очередь.

### 2.6. Общая БД-инфраструктура и параметризованный раннер Alembic (`db/`)
1. **`db/base.py`:**
   - Задай единый `NAMING_CONVENTION` (`ix_`, `uq_`, `ck_`, `fk_`, `pk_`).
   - Реализуй фабрику `make_schema_base(schema: str) -> type[DeclarativeBase]`, создающую базовый класс с `MetaData(schema=schema, naming_convention=NAMING_CONVENTION)`.
   - Реализуй хелпер `create_session_factory(database_url: str) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]` поверх `psycopg[binary]` (URL — `postgresql+psycopg://`, как в ядре `ai-runner`).
2. **`db/cli.py` + точка входа `ai-migrate` в `libs/ai_runner_client/pyproject.toml`:**
   - Перед чтением `os.getenv("DATABASE_URL")` вызывай `load_dotenv(override=False)` (из `python-dotenv`), чтобы локальный запуск `uv run ai-migrate ...` автоматически подхватывал `DATABASE_URL` из корневого `.env`, а в Docker-контейнере приоритет оставался за переменными окружения процесса.
   - Команды: `ai-migrate <service_package> [--db-url ...] <upgrade [rev] | downgrade [rev] | revision -m "..." [--no-autogenerate] | current | history>`.
   - `build_alembic_config(package_name: str, database_url: str)`:
     - динамически импортирует `<package_name>.models` (если модели разнесены по подмодулям, `models/__init__.py` реэкспортирует `Base` и все таблицы);
     - читает `schema = Base.metadata.schema` (падает с понятной ошибкой, если схема не задана);
     - вычисляет каталог ревизий `Path(models_mod.__file__).resolve().parent / "migrations"`;
     - создаёт `alembic.config.Config()` в памяти без `.ini`-файла:
       - `script_location = str(Path(__file__).parent / "template")`
       - `version_locations = str(versions_dir)`
       - `cfg.attributes["target_metadata"] = Base.metadata`
       - `cfg.attributes["schema"] = schema`
       - `cfg.attributes["database_url"] = database_url`
   - При генерации ревизии вызывает `command.revision(cfg, message=..., autogenerate=..., version_path=str(versions_dir))`.
3. **`db/template/env.py` и `db/template/script.py.mako`:**
   - `env.py` перед запуском миграций выполняет `CREATE SCHEMA IF NOT EXISTS "<schema>"` и `connection.commit()`.
   - Настраивает `context.configure(..., target_metadata=target_metadata, include_schemas=True, include_name=include_name, version_table_schema=schema, compare_type=True)`, где `include_name` пропускает только `name == schema` при `type_ == "schema"`.
   - Используй `hatchling` в `libs/ai_runner_client/pyproject.toml`, чтобы `db/template/script.py.mako` гарантированно попадал в wheel внутри Docker-образов.

---

## Шаг 3 (Этап 1). Универсальный Telegram-бот (`services/tg_universal_bot`)

### 3.1. Конфигурация окружения (`env_settings.py` и `services/tg_universal_bot/.env.example`)
Наследуй `BaseClientEnvSettings`:
- Локальные поля:
  - `service_code: str` (`SERVICE_CODE`, например `tg_dental_bot`)
  - `display_name: str` (`DISPLAY_NAME`, например `Telegram-бот стоматологии ДентаПлюс`)
  - `telegram_bot_token: SecretStr` (`TELEGRAM_BOT_TOKEN`)
- `model_config = SettingsConfigDict(env_file=(".env", "services/tg_universal_bot/.env"), env_file_encoding="utf-8", extra="ignore")`.
- В `services/tg_universal_bot/.env.example` укажи `SERVICE_CODE`, `DISPLAY_NAME`, `TELEGRAM_BOT_TOKEN` (с комментарием, что любую переменную из корневого `.env` можно переопределить здесь).

### 3.2. Динамический конфиг для SQLAdmin (`bot_config.py`)
Pydantic v2 модель `TelegramBotConfig(BaseModel)` с понятными `Field(description=...)`:
- `mode: Literal["single", "multi"] = "single"`
- `default_agent: str = "Dental Support"`
- `available_agents: list[AgentOption] = []` (`agent_name`, `title`, `description`)
- `operator_chat_id: int | None = None` — ID супергруппы операторов с включёнными темами (Forum Topics).
- `use_forum_topics: bool = True`
- `welcome_message`, `maintenance_message`, `escalation_user_notice`, `release_user_notice`, `error_fallback_message`
- `request_timeout_seconds: int = 60`

### 3.3. Модели БД и репозиторий (`models.py`, `repository.py`)
- `Base = make_schema_base("tg_bot")`.
- Таблица `tg_bot.user_sessions`:
  - `user_id`: `BigInteger`, PK.
  - `chat_id`: `BigInteger`, nullable=False.
  - `service_code`: `String(128)`, nullable=False, index=True.
  - `active_agent`: `String(255)`, nullable=False.
  - `session_id`: `String(255)`, nullable=False, unique=True, index=True.
  - `is_escalated`: `Boolean`, nullable=False, default=False, server_default="false".
  - `topic_id`: `BigInteger`, nullable=True, index=True.
  - `last_escalation_id`: `BigInteger`, nullable=True, index=True (для идемпотентной обработки повторных `EscalationEvent`).
  - `updated_at`: `DateTime(timezone=True)`, server_default=`func.now()`, onupdate=`func.now()`.
- Репозиторий (`TgSessionRepository`): `get_or_create_session`, `get_session_by_session_id`, `set_active_agent`, `mark_escalated(session_id, topic_id, escalation_id)`, `clear_escalation(session_id)`, `get_session_by_topic_id(topic_id)`.
- Создай стартовую миграцию в `services/tg_universal_bot/src/tg_universal_bot/migrations/`.

### 3.4. Логика обработчиков (`main.py`, `handlers/user.py`, `handlers/operator.py`)
- В `main.py` при старте вызывай `configure_logging(settings.log_level, settings.app_log_format, service_code=settings.service_code)` и передавай `session_id`, `agent`, `escalation_id` в `extra` при логировании ключевых событий.
1. **Проверка `config_manager.is_active`:** если `False` — отвечать `config.maintenance_message` и не обращаться к `ai-runner`.
2. **`/start` и `/switch`:**
   - В режиме `single`: отправляет `welcome_message`.
   - В режиме `multi`: показывает inline-клавиатуру из `available_agents`; при выборе сохраняет `active_agent` и формирует `session_id = f"tg:{service_code}:{user_id}:{agent_slug}"`.
3. **Входящее сообщение пользователя:**
   - Если `is_escalated == True` и задан `topic_id` — пересылает текст пользователя напрямую в топик супергруппы операторов без вызова `/run`.
   - Иначе: отправляет `ChatAction.TYPING`, вызывает `ai_runner.run_agent(...)` с `client_context = {"channel": "telegram", "service_code": service_code, "chat_id": chat_id, "user_id": user_id, "username": username, "full_name": full_name}`.
   - Если `response.output` не пустой — отправляет ответ через `formatting.py`.
   - Если `response.escalated == True` — помечает `is_escalated = True` в БД.
4. **Идемпотентная обработка `EscalationEvent` из RabbitMQ:**
   - Прочитай сессию в БД по `event.session_id`.
   - **Проверка дубликата до вызова Telegram API:** если `session.last_escalation_id is not None and session.last_escalation_id >= event.escalation_id` — запиши `INFO`-лог (`duplicate escalation_id ignored`) и сразу заверши обработчик (консьюмер отправит `ack`) без создания топика и без повторной отправки карточки.
   - Если задан `config.operator_chat_id`:
     - при `use_forum_topics=True`: если у сессии уже есть открытый `topic_id` при `is_escalated == True`, переиспользуй его; иначе создай новый топик (`bot.create_forum_topic`) вида `✈️ [TG] 🔴 #{event.escalation_id} [{event.urgency}] Иван Петров`;
     - опубликуй карточку тикета (`Тикет #{event.escalation_id}`, `agent_name`, `urgency`, `reason`, `summary`, контакты пользователя) + inline-кнопку **`✅ Вернуть диалог боту`** (`callback_data=f"release:{session_id}"`);
     - в одной транзакции сохрани `topic_id`, `is_escalated = True` и `last_escalation_id = event.escalation_id` в `tg_bot.user_sessions`.
5. **Обработчики операторов (`handlers/operator.py`):**
   - Сообщение оператора в топике, найденном в `tg_bot.user_sessions` (чужие топики игнорируются), пересылается пользователю в личный чат.
   - Нажатие **`✅ Вернуть диалог боту`**: вызывает `ai_runner.release_session(session_id)`, снимает `is_escalated` в БД (сбрасывает `topic_id = None`, сохраняя `last_escalation_id`), закрывает топик (`bot.close_forum_topic`), обновляет карточку («Тикет закрыт») и отправляет пользователю `config.release_user_notice`.

---

## Шаг 4 (Этап 2). Веб-виджет чата (`services/web_chat_widget`)

### 4.1. Конфигурация окружения (`env_settings.py` и `services/web_chat_widget/.env.example`)
Наследуй `BaseClientEnvSettings`:
- Локальные поля:
  - `service_code: str` (`SERVICE_CODE`, например `web_dental_widget`)
  - `display_name: str` (`DISPLAY_NAME`, например `Веб-виджет стоматологии ДентаПлюс`)
  - `operator_tg_bot_token: SecretStr | None = None` (`OPERATOR_TG_BOT_TOKEN` — **отдельный** токен служебного бота-моста, не совпадающий с `TELEGRAM_BOT_TOKEN` у `tg_universal_bot`, чтобы оба сервиса могли без конфликта `TelegramConflictError` слушать ответы операторов в одной и той же супергруппе).
- `model_config = SettingsConfigDict(env_file=(".env", "services/web_chat_widget/.env"), env_file_encoding="utf-8", extra="ignore")`.
- В `services/web_chat_widget/.env.example` укажи `SERVICE_CODE`, `DISPLAY_NAME`, `OPERATOR_TG_BOT_TOKEN`.

### 4.2. Динамический конфиг для SQLAdmin (`widget_config.py`)
```python
class TelegramBridgeConfig(BaseModel):
    operator_chat_id: int | None = None
    use_forum_topics: bool = True


class CrmBridgeConfig(BaseModel):
    webhook_url: str | None = None
    channel_id: str | None = None


class WebWidgetConfig(BaseModel):
    default_agent: str = "Dental Support"
    allowed_origins: list[str] = ["*"]
    operator_bridge: Literal["telegram", "crm", "none"] = "telegram"
    telegram_bridge: TelegramBridgeConfig = Field(default_factory=TelegramBridgeConfig)
    crm_bridge: CrmBridgeConfig = Field(default_factory=CrmBridgeConfig)
    widget_title: str = "Онлайн-консультант"
    accent_color: str = "#2563eb"
    welcome_message: str = "Здравствуйте! Чем я могу помочь?"
    maintenance_message: str = "Чат временно недоступен. Попробуйте позже."
    escalation_user_notice: str = "Подключаю оператора. Вы можете продолжать писать в этот чат."
    release_user_notice: str = "Оператор завершил диалог. Виртуальный ассистент снова на связи!"
    error_fallback_message: str = "Произошла временная ошибка. Попробуйте повторить сообщение."
    request_timeout_seconds: int = 60
```

### 4.3. Модели БД и репозиторий (`models.py`, `repository.py`)
- `Base = make_schema_base("web_widget")`.
- Таблица `web_widget.chat_sessions` (транспортно-нейтральная схема под любой мост):
  - `session_id`: `String(255)`, PK (формат `web:{service_code}:{uuid}`).
  - `service_code`: `String(128)`, nullable=False, index=True.
  - `visitor_name`: `String(255)`, nullable=True.
  - `page_url`: `Text`, nullable=True.
  - `is_escalated`: `Boolean`, nullable=False, default=False, server_default="false".
  - `bridge_type`: `String(32)`, nullable=True (`"telegram"`, `"crm"`).
  - `external_thread_id`: `String(255)`, nullable=True, index=True (для Telegram — строка `str(topic_id)`, для CRM — ID тикета/чата).
  - `last_escalation_id`: `BigInteger`, nullable=True, index=True (для идемпотентной обработки повторных `EscalationEvent`).
  - `created_at` / `updated_at`: `DateTime(timezone=True)`.
- Таблица `web_widget.chat_messages`:
  - `id`: `BigInteger`, PK, autoincrement.
  - `session_id`: `String(255)`, FK -> `web_widget.chat_sessions.session_id` (`ON DELETE CASCADE`), index=True.
  - `role`: `String(32)`, nullable=False (`"user"`, `"assistant"`, `"operator"`, `"system"`).
  - `content`: `Text`, nullable=False.
  - `created_at`: `DateTime(timezone=True)`, server_default=`func.now()`, index=True.
- Создай стартовую миграцию в `services/web_chat_widget/src/web_chat_widget/migrations/`.

### 4.4. Мосты к операторам (`bridges/` — паттерн Strategy) и идемпотентность `on_escalation`
1. **`bridges/base.py` (`Protocol OperatorBridge`):**
   - `async def start(self) -> None`
   - `async def stop(self) -> None`
   - `async def open_ticket(self, event: EscalationEvent) -> str | None` — создаёт тред/тикет и возвращает `external_thread_id`.
   - `async def forward_user_message(self, thread_id: str, text: str, sender_name: str) -> None`
   - `async def close_ticket(self, thread_id: str) -> None`
   - В конструктор моста передаются async-колбэки `on_operator_reply(session_id: str, text: str)` и `on_operator_release(session_id: str)`.
2. **`bridges/telegram_forum.py` (`TelegramForumBridge`):**
   - Работает поверх `aiogram` с `OPERATOR_TG_BOT_TOKEN`, читает `operator_chat_id` и `use_forum_topics` из актуального `config_manager.current_config.telegram_bridge`.
   - При `open_ticket(event)` создаёт топик вида `🌐 [Web] 🔴 #{event.escalation_id} [{event.urgency}] {visitor_name}`, отправляет карточку тикета с URL страницы, причиной, саммари и кнопкой **`✅ Вернуть диалог боту`**, возвращает `str(topic_id)`.
   - Слушает сообщения операторов в супергруппе: ищет сессию по `external_thread_id == str(message_thread_id)` и `bridge_type == "telegram"` (чужие топики от `tg_universal_bot` игнорируются) и вызывает `on_operator_reply`.
   - По нажатию кнопки возврата вызывает `on_operator_release`, закрывает топик и редактирует карточку.
3. **`bridges/__init__.py` (`create_operator_bridge`):**
   - Возвращает `TelegramForumBridge` при `operator_bridge == "telegram"` и заданном `OPERATOR_TG_BOT_TOKEN`.
   - Для `"none"` или пока не реализованного `"crm"` возвращает `NoOpBridge` с явным предупреждением в лог (без падения сервиса), оставляя чистую точку подключения будущего `CrmWebhookBridge`.
4. **Идемпотентный обработчик `on_escalation(event: EscalationEvent)` в `web_chat_widget`:**
   - Проверь в БД по `event.session_id`: если `session.last_escalation_id is not None and session.last_escalation_id >= event.escalation_id` — залогируй дубликат (`INFO`) и выйди без вызова `bridge.open_ticket(...)`.
   - Если `session.is_escalated == True` и уже задан `external_thread_id` — переиспользуй существующий тред вместо открытия второго.
   - Иначе вызови `bridge.open_ticket(event)` и в одной транзакции сохрани `bridge_type`, `external_thread_id`, `is_escalated = True` и `last_escalation_id = event.escalation_id`.

### 4.5. FastAPI маршруты, WebSocket и встроенный виджет (`main.py`, `routes.py`, `connection_manager.py`, `static/`)
- В `main.py` при старте вызывай `configure_logging(settings.log_level, settings.app_log_format, service_code=settings.service_code)`.
- `GET /health` — проверка готовности сервиса.
- `GET /widget/config` — публичная часть `WebWidgetConfig` (заголовок, цвет, приветствие, `is_active`) с динамической проверкой `Origin` по `config.allowed_origins`.
- `GET /widget.js` — встраиваемый скрипт на чистом JS (Shadow DOM для изоляции стилей от сайта, хранение `session_id` в `localStorage`, авто-переподключение WebSocket, загрузка истории сообщений при открытии).
- `GET /demo` — локальная HTML-страница `demo.html` для проверки виджета в браузере.
- `WS /ws/chat?session_id=...`:
  - при подключении регистрирует сокет в `ConnectionManager` и отдаёт историю последних сообщений из `web_widget.chat_messages`;
  - сохраняет каждое сообщение пользователя в `web_widget.chat_messages`;
  - при `is_escalated == True` пересылает сообщение через `bridge.forward_user_message(...)`;
  - при `ACTIVE` вызывает `ai_runner.run_agent(...)` с `client_context = {"channel": "web", "service_code": service_code, "page_url": page_url, "full_name": visitor_name}`, сохраняет ответ ассистента и отправляет его в WebSocket;
  - в колбэке `on_operator_reply` сохраняет ответ оператора в `web_widget.chat_messages` и пушит его в активный WebSocket (если вкладка закрыта — пользователь увидит сообщение при следующем открытии из истории);
  - в колбэке `on_operator_release` вызывает `ai_runner.release_session(session_id)`, сбрасывает `is_escalated` и `external_thread_id` (сохраняя `last_escalation_id`), сохраняет и отправляет `release_user_notice`.

---

## Шаг 5. Инициализация БД, Dockerfile, Docker Compose и Makefile

### 5.1. Идемпотентный скрипт создания БД (`scripts/init_db.sh`)
Создай исполняемый скрипт `scripts/init_db.sh` (`chmod +x`), который подготавливает БД `ai_runner_clients` в уже работающем PostgreSQL-контейнере ядра `ai-runner`:
- Читает параметры из корневого `.env` и переменных окружения (без хардкода паролей в скрипте):
  - разбирает пользователя, пароль и имя БД из `DATABASE_URL` (через однострочный Python/urllib.parse, чтобы корректно обрабатывать спецсимволы и URL-encoding);
  - `AI_RUNNER_POSTGRES_CONTAINER` (по умолчанию `ai-runner-loc-postgres-1`, можно переопределить при вызове);
  - `POSTGRES_SUPERUSER` (по умолчанию `postgres`, либо передаётся из окружения).
- Выполняет через `docker exec -i "$AI_RUNNER_POSTGRES_CONTAINER" psql -v ON_ERROR_STOP=1 -U "$POSTGRES_SUPERUSER" -d postgres` идемпотентные SQL-команды (передавая значения через `psql -v` и `format('%I'/'%L', ...)` для защиты от SQL-инъекций и спецсимволов в пароле):
  1. Создаёт роль (если отсутствует) с `LOGIN PASSWORD` и при необходимости обновляет пароль существующей роли (или оставляет существующую без ошибки).
  2. Создаёт базу данных `ai_runner_clients` с `OWNER` = роль клиента (через `SELECT format('CREATE DATABASE %I OWNER %I', ...) WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = ...) \gexec`).
  3. Выдаёт права `GRANT ALL PRIVILEGES ON DATABASE ...` (владелец базы в PostgreSQL 17 имеет право выполнять `CREATE SCHEMA IF NOT EXISTS "tg_bot"` / `"web_widget"` внутри `ai-migrate`).
- В `README.md` укажи запуск `make init-db` для существующего стенда и упомяни, что при чистой инициализации нового сервера `ai_runner_clients` можно дополнительно перечислить в `POSTGRES_MULTIPLE_DATABASES` ядра `ai-runner`.

### 5.2. `Dockerfile` каждого сервиса (`services/tg_universal_bot/Dockerfile` и `services/web_chat_widget/Dockerfile`)
- Базовый образ: `python:3.13-slim`, установка `uv` (копированием из `ghcr.io/astral-sh/uv`), запуск от non-root пользователя (uid `10001`).
- Контекст сборки — корень репозитория (`context: .`).
- Установка зависимостей строго для одного пакета workspace, чтобы не тащить лишние библиотеки соседних сервисов:
  - для бота: `uv sync --frozen --no-dev --package tg-universal-bot`
  - для виджета: `uv sync --frozen --no-dev --package web-chat-widget`

### 5.3. `docker-compose.yml` (в стиле мастер-файла `ai-runner`)
- Заголовок проекта: `name: ${PROJECT_NAME:-ai-runner-clients}-${PROJECT_ENVIRONMENT:-loc}`.
- Общая секция логирования:
  ```yaml
  x-logging: &default-logging
    driver: local
    options:
      max-size: ${DOCKER_LOG_MAX_SIZE:-20m}
      max-file: ${DOCKER_LOG_MAX_FILE:-5}
  ```
- Внешняя сеть `runner_mesh`:
  ```yaml
  networks:
    runner_mesh:
      external: true
      name: ${AI_RUNNER_DOCKER_NETWORK:-ai-runner-loc_runner_mesh}
  ```
- Сервис `tg-universal-bot` (`profiles: ["tg"]`, `restart: unless-stopped`, `logging: *default-logging`, `networks: [runner_mesh]`):
  - `env_file: [".env", "services/tg_universal_bot/.env"]`
  - entrypoint: `ai-migrate tg_universal_bot upgrade head && python -m tg_universal_bot.main`
- Сервис `web-chat-widget` (`profiles: ["web"]`, `restart: unless-stopped`, `logging: *default-logging`, `networks: [runner_mesh]`, порт `"127.0.0.1:${WEB_WIDGET_PORT:-8080}:8080"`):
  - `env_file: [".env", "services/web_chat_widget/.env"]`
  - entrypoint: `ai-migrate web_chat_widget upgrade head && uvicorn web_chat_widget.main:app --host 0.0.0.0 --port 8080`

### 5.4. `Makefile` в корне репозитория
- `make sync` (`uv sync --all-packages`)
- `make lint` (`uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy libs services`)
- `make test` (`uv run pytest tests/unit`)
- `make init-db` (`./scripts/init_db.sh`)
- `make migrate-tg` / `make migrate-web` (`uv run ai-migrate ... upgrade head`)
- `make up-tg` / `make up-web` / `make down`

---

## Шаг 6. Тесты и критерии приёмки
1. **Unit-тесты (`tests/unit/`):**
   - `test_settings.py`: сервисный `.env` перекрывает корневой `.env`, переменные окружения ОС имеют высший приоритет над обоими файлами, а посторонние ключи игнорируются (`extra="ignore"`).
   - `test_logging.py`: JSON-форматтер выдаёт валидный JSON с полями `level`, `message`, `service_code` и проброшенными `session_id` / `agent` / `escalation_id` (совместимость с `loki.process "json"` в Alloy).
   - `test_http_client.py`: сериализация `RunRequest` с `client_context`, парсинг `RunResponse` (`escalated=True`), вызов `/release` и `/clients/register`.
   - `test_config_manager.py`: регистрация при старте, hot-reload при `client.config_updated`, игнорирование устаревшей `config_version`, сохранение старого конфига при невалидном обновлении.
   - `test_escalation_consumer.py`: объявление `topic`-exchange `support.escalations`, объявление durable-очереди `support.escalation.{service_code}`, биндинг с `routing_key = service_code`, парсинг `EscalationEvent` с `escalation_id`, `ack` / `nack`.
   - `test_db_migrate.py`: `build_alembic_config` корректно находит `Base.metadata`, имя схемы и каталог `migrations/` для пакета сервиса; `include_name` пропускает только свою схему и отфильтровывает чужие; `ai-migrate` подхватывает `DATABASE_URL` из `.env` при отсутствии переменной в ОС и не перезаписывает уже заданную переменную ОС (`override=False`).
   - `test_tg_bot_handlers.py`: маршрутизация в `ai-runner` при `ACTIVE`, прямая пересылка в топик при `ESCALATED`, оформление карточки с `#escalation_id`, возврат диалога боту, **идемпотентность** (повторный `EscalationEvent` с тем же или меньшим `escalation_id` не вызывает `create_forum_topic` повторно и не дублирует карточку).
   - `test_web_widget.py`: сохранение истории сообщений, пересылка в `OperatorBridge` при `ESCALATED`, игнорирование чужих топиков в `TelegramForumBridge`, работа `on_operator_reply` / `on_operator_release`, `NoOpBridge` при выборе `crm` / `none`, **идемпотентность** (повторный `EscalationEvent` с тем же `escalation_id` не вызывает `bridge.open_ticket` повторно).
2. Проверка скрипта и конфигурации Compose: `bash -n scripts/init_db.sh` и `docker compose --profile tg --profile web config` (при наличии `.env` или переменных) проходят без ошибок.
3. `uv sync --all-packages`, `make lint` (`ruff` + `mypy`) и `make test` проходят без ошибок в едином корневом `.venv`.

---

## Шаг 7 (Этап 3). Режим `multi` и поагентные сессии в `tg_universal_bot` — **Выполнена**

Доработать `services/tg_universal_bot`, чтобы:
1. состояние сессии и эскалации хранилось отдельно для каждого агента пользователя (синхронно с сессиями `tg:<service_code>:<user_id>:<agent_slug>` в ядре `ai-runner`), а активная эскалация одного агента не блокировала переключение и диалог с другим;
2. в меню выбора агентов в режиме `multi` выводились заполненные описания (`AgentOption.description`), а кнопка текущего выбранного агента отмечалась префиксом `✅ `.

### 7.1. Разделение модели сессий по агентам (`models.py`, `repository.py`, Alembic)
1. **Разделить хранение выбранного агента и поагентного состояния:**
   - В `UserSession` оставить привязку пользователя к текущему активному агенту (`user_id`, `active_agent`).
   - Вынести поагентное состояние в отдельную таблицу `UserAgentSession` с уникальным ограничением по `(user_id, agent_name)` и уникальным полем `session_id` (`tg:<service_code>:<user_id>:<agent_slug>`).
   - Перенести в `UserAgentSession` поля: `session_id`, `is_escalated`, `topic_id`, `last_escalation_id`, `escalation_activity_at`, `escalation_expires_at`, `cancel_message_id`.
2. **Обновить методы репозитория (`repository.py`):**
   - Перевести `build_release_statement`, `release_if_escalated`, `find_by_session_id`, `set_escalated`, `touch_escalation_activity`, `list_escalated` и сохранение/очистку `cancel_message_id` на работу с `UserAgentSession` по `session_id`.
   - Атомарный CTE-запрос в `release_if_escalated`, консьюмер TTL-таймаутов и возврат диалога оператором должны изменять статус строго в рамках конкретной записи `UserAgentSession`, не затрагивая остальные сессии пользователя.
3. **Миграция Alembic:**
   - Сгенерировать ревизию через `autogenerate`, проверить её вручную и применить `upgrade head` к локальной БД.

### 7.2. Переключение агентов во время эскалации и маршрутизация сообщений (`handlers/user.py`)
1. **Снять блокировку переключения агента при эскалации:**
   - Убрать проверку `if session.is_escalated:` в callback-обработчике выбора агента (`agent:<agent_name>`), чтобы пользователь мог в любой момент переключиться на другого специалиста из меню.
   - При нажатии на кнопку агента:
     - обновить `active_agent` в `UserSession` и при необходимости создать запись `UserAgentSession` для выбранного агента;
     - обновить inline-клавиатуру сообщения с меню (`edit_message_reply_markup`), перенеся отметку `✅ ` на кнопку нового активного агента;
     - отправить пользователю короткое подтверждение смены специалиста (например, `✅ Активный ассистент: {title}`).
2. **Маршрутизация входящих сообщений и `/start`:**
   - При получении текстового сообщения от пользователя загружать `UserAgentSession` для текущего `session.active_agent` и проверять `is_escalated` (а также ленивую проверку просрочки `escalation_expires_at <= now`) только для этого агента:
     - если активный агент в статусе `ACTIVE` — отправлять запрос в `ai-runner` с его `session_id`;
     - если активный агент в статусе `ESCALATED` — пересылать сообщение в его тикет в группе операторов.
   - В обработчике `/start`: если текущая сессия `session.active_agent` находится в статусе эскалации, освободить её через `EscalationReleaseUseCase.release(session_id, reason="user_cancel")` (с закрытием карточки/топика в группе операторов и снятием кнопки отмены), после чего показать меню выбора агентов.

### 7.3. Меню выбора агентов с описаниями и отметкой активного (`handlers/user.py`, `aiogram_gateway.py`, `formatting.py`)
1. **Вывод `AgentOption.description` в тексте меню:**
   - При формировании текста меню в режиме `multi` проверить, есть ли среди `config.available_agents` хотя бы один агент с непустым `description` (`agent.description and agent.description.strip()`).
   - Если такие описания есть, добавить в текст сообщения список строк:
     `• <b>{escape_html(agent.title)}</b> — {escape_html(agent.description.strip())}`
     (с обязательным HTML-экранированием `title` и `description` под `ParseMode.HTML`).
   - Если `description` не заполнено ни у одного агента, сохранять текущий компактный формат сообщения без лишних пустых строк.
2. **Индикация активного агента на inline-кнопке:**
   - Передавать `active_agent` в конструктор inline-клавиатуры (`aiogram_gateway.py`) и для кнопки текущего выбранного агента добавлять префикс `✅ ` (например, `✅ Dental Support`).

### 7.4. Тесты и проверка
1. Добавить unit-тесты на:
   - переключение в режиме `multi` между эскалированным агентом A (`Support Escalator`) и свободным агентом B (`Dental Support`): сообщения для B уходят в `ai-runner` и не попадают в группу операторов, а после обратного переключения на A сообщения снова пересылаются в открытый тикет агента A;
   - изоляцию освобождения сессии: закрытие тикета агента A (оператором, кнопкой отмены, `/start` или по TTL-таймауту) не меняет состояние сессии агента B;
   - рендер меню выбора агентов в режиме `multi`: с заполненными `description` (включая экранирование HTML-символов), без `description` у всех агентов, а также наличие префикса `✅ ` на кнопке активного агента при `/start` и после переключения по callback.
2. Прогнать `make lint` и `make test`.

---

## Шаг 8. Разделение сборки образов и запуска сервисов в `Makefile` — **Выполнена**

Разделить сборку Docker-образов и запуск контейнеров, чтобы пересборка была явной операцией:
1. Цели `build-tg`, `build-web`, `build-migrate` собирают образы через `docker compose build` (включая зависимость `db_upgrade`) без запуска контейнеров; добавить их в `.PHONY` и снабдить `##`-описаниями для `make help`.
2. Из целей `up-tg` и `up-web` убрать флаг `--build`, чтобы запуск не инициировал пересборку образов.
3. Проверить `make --dry-run build-tg build-web up-tg up-web` и `make help`: команды корректно формируются, в `up-*` отсутствует `--build`.

---

## Шаг 9. Форматирование ответов агента и меню выбора в `tg_universal_bot` — **Выполнена**

### 9.1. Заголовок агента и базовый Markdown (`formatting.py`, `handlers/user.py`)
1. В режиме `multi` ответ агента начинается с заголовка `<b>{agent_name}</b>\n\n` и отправляется с `parse_mode="HTML"`; текст ответа и имя агента предварительно экранируются (`html.escape`).
2. Базовый Markdown из ответа/базы знаний конвертируется в теги Telegram: `**жирный**` -> `<b>жирный</b>`, `*курсив*` -> `<i>курсив</i>`, `` `код` `` -> `<code>код</code>` (fenced-блоки -> `<pre>`), чтобы в чате не оставалось сырых звёздочек.
3. При разбиении длинного ответа заголовок добавляется только к первому чанку, а его длина учитывается при нарезке.
4. В режиме `single` заголовок с именем агента не добавляется.

### 9.2. Текст сообщения выбора агента (`formatting.py`, `aiogram_gateway.py`)
1. Нижняя часть меню в `/start` и при переключении по кнопке:
   ```html
   Текущий агент: <b>{agent_name}</b>.
   При необходимости выберите другого агента из списка.
   ```
2. При переключении агента обновляется не только клавиатура (`✅ `), но и текст сообщения (`edit_message_text` с актуальным `reply_markup`).

### 9.3. Тесты и проверка
1. Unit-тесты на форматирование ответа в `multi`/`single`: заголовок агента, экранирование HTML, конвертация Markdown, разбиение длинного ответа (заголовок только в первом чанке), обновление текста меню при переключении агента.
2. Прогнать `make lint` и `make test`.

---

## Шаг 10. Переход с привязки по `agent_name` / slug на устойчивую привязку по `agent_id` (Expand-фаза) — **Выполнена**

Цель: подготовить схему БД, конфиги и логику обоих клиентских сервисов к привязке к агенту по `agent_id` (`agents.id` в `ai-runner`, тип `int4` / `Integer`), сохранив **полную обратную совместимость** со старыми конфигами (только `agent_name`) и без обязательного backfill в миграции.

### 10.1. Миграции БД (Alembic) и SQLAlchemy-модели
Добавить nullable-колонки с индексами, НЕ удаляя существующие `agent_name` / `active_agent` и НЕ выполняя backfill внутри миграции:
- `tg_bot.user_agent_sessions`: `agent_id: int | None` (`Integer`, nullable, index).
- `tg_bot.user_sessions`: `active_agent_id: int | None` (`Integer`, nullable, index).
- `web_widget.chat_sessions`: `agent_id: int | None` (`Integer`, nullable, index).

### 10.2. Схемы конфигурации сервисов (`bot_config.py`, `widget_config.py`)
- `TelegramBotConfig.default_agent_id: int | None = None` и `WebWidgetConfig.default_agent_id: int | None = None` рядом с `default_agent`.
- `AgentOption.agent_id: int | None = None` рядом с `agent_name` (в `tg_universal_bot`).
- `default_agent` и `agent_name` остаются fallback на переходный период; валидируются оба варианта конфига (старый и новый).
- Хелпер `resolve_agent_id(config, agent_name)` (в `bot_config.py`): сначала `available_agents[i].agent_id`, затем `default_agent_id` для `default_agent`, иначе `None` (fallback по имени).

### 10.3. Генерация `session_id` и резолв агента
- `build_session_id(service_code, user_id, agent, agent_id=None)` в `tg_universal_bot`: при известном `agent_id` формат `tg:{service_code}:{user_id}:{agent_id}`, иначе прежний `tg:{service_code}:{user_id}:{agent_slug}`.
- При выборе агента и старте/обработке сессии в обоих сервисах: приоритет `agent_id`, fallback по `agent_name`.
- **Ленивое заполнение (lazy backfill):** если при обработке сообщения найден `agent_id`, а в существующей записи `tg_bot.user_agent_sessions` / `tg_bot.user_sessions` / `web_widget.chat_sessions` поле `agent_id` / `active_agent_id` ещё `NULL`, обновить его и (для `tg_universal_bot`) привести `session_id` к формату `:{agent_id}` (переименование пропускается, если целевой `session_id` занят другой строкой).
- При вызове API `ai-runner` передавать `agent_id` в `client_context` (путь `/agents/{agent_name}/run` и `RunRequest` публичного контракта не меняются — `agent_name` остаётся для обратной совместимости и логов).

### 10.4. Тесты и проверка
1. Unit-тесты: валидация старого и нового конфигов; выбор агента и сохранение `agent_id` / `active_agent_id`; ленивое заполнение при `agent_id IS NULL`; формат `session_id` с `agent_id` и fallback на slug; сценарий переименования агента (связь по `agent_id` и `session_id` не теряется).
2. Прогнать `pytest`, `ruff`, `mypy`.

---

## Шаг 11. Полный переход на вызов агентов по `agent_id` (Contract-фаза) и фикс сессии виджета

Цель: убрать временную совместимость Шага 10 и вызывать агентов строго по устойчивому
идентификатору `agent_id` (`POST /api/v1/agents/{agent_id}/run`), а также гарантировать,
что `session_id` веб-виджета не пересоздаётся при повторном открытии чата.

### 11.1. SDK вызова `ai-runner` (`libs/ai_runner_client`)
- `AiRunnerClient.run_agent(agent_id: int, prompt: str, session_id: str, client_context: dict[str, Any] | None = None) -> RunResponse` -> `POST /api/v1/agents/{agent_id}/run`.
- Убрать из сигнатуры и URL `agent_name` и любые fallback-ветки на имя агента.
- Убрать временную передачу `client_context["agent_id"]`: идентификатор больше не часть тела запроса, он в маршруте.
- Обновить docstring `RunRequest` (путь контракта) и все места вызова в `tg_universal_bot` и `web_chat_widget` (включая `ports.AgentRunner`).

### 11.2. `tg_universal_bot`: вызов строго по `agent_id`
- `AgentOption.agent_id` и `TelegramBotConfig.default_agent_id` остаются в конфиге, но `resolve_agent_id(...)` обязан вернуть `int` для любого агента из конфига; если `agent_id` не задан — вызов не выполняется: в `ERROR`-лог и пользователю сообщение об ошибке конфигурации (без fallback по имени).
- Формат `session_id` только `tg:{SERVICE_CODE}:{tg_user_id}:{agent_id}`; `agent_slug` используется лишь для создания записи до получения `agent_id` (Expand-совместимость записей) и больше не участвует в вызове API.
- `client_context` больше не содержит `agent_id`; в логах вызова остаются `session_id`, `agent`, `agent_id`.

### 11.3. `web_chat_widget`: вызов по `agent_id` и стабильный `session_id`
1. **Вызов агента:** `_run_agent` использует `config.default_agent_id`; при `None` — `ERROR`-лог и `notice` пользователю, обращение к `ai-runner` не выполняется.
2. **Фронтенд (`static/widget.js`):**
   - ключ `localStorage` неймспейснут по `service_code` (`ai_runner_widget_session:{service_code}`), старое значение `ai_runner_widget_session_id` мигрирует однократно;
   - новый `session_id` (`web:{uuid}`) генерируется только если хранилище действительно пусто; при недоступном `localStorage` (приватный режим) сессия кэшируется в памяти вкладки, а не перегенерируется на каждое переподключение;
   - сброс сессии — только по явной команде («Начать новый диалог» / удаление ключа).
3. **Бэкенд (`routes.py`, `repository.py`):** валидный `session_id` от клиента всегда используется для `get_or_create_session`; перезапуск контейнера и повторное открытие страницы не сбрасывают и не перевыпускают `session_id`.

### 11.4. Тесты и проверка
1. SDK: запрос уходит строго на `POST /api/v1/agents/{agent_id}/run` (имя агента в пути не используется), `client_context` не содержит `agent_id`.
2. `tg_universal_bot` и `web_chat_widget`: все вызовы SDK идут с `agent_id`; при отсутствующем `agent_id` в конфиге — понятная ошибка и отсутствие обращения к `ai-runner`.
3. `web_chat_widget`: повторное открытие виджета в том же браузере переиспользует `session_id` из `localStorage` (новый UUID не генерируется, используется существующая сессия и её история).
4. Прогнать `make lint` и `make test`.

---

## Шаг 12. RabbitMQ `TaskRequest` по `agent_id` и сохранение сообщений `operator` / `system` в `ai-runners` — **Выполнена**

Цель: перевести отправку задач в RabbitMQ (`TaskRequest`) на `agent_id: int` в соответствии с обновлённым AMQP-контрактом `ai-runners`, а также добавить в SDK и клиентские сервисы best-effort сохранение сообщений с ролями `operator` и `system`.

### 12.1. RabbitMQ / AMQP-транспорт (`agent_id` вместо `agent_name`)
- Статус: выполнено ранее. В `ai-runner-clients` задачи в RabbitMQ не публикуются —
  вызов агента идёт по HTTP `POST /api/v1/agents/{agent_id}/run` (Шаг 11), а
  `TaskRequest` в ядре `ai-runner` уже объявляет обязательный `agent_id: int`.
- Найти все места формирования и отправки `TaskRequest` / AMQP-сообщений в `ai-runners`.
- Передавать обязательный `agent_id: int` (поле `agent` / `agent_name` оставлять только если оно требуется контрактом `TaskRequest` как отображаемое имя для логов, без использования для поиска агента).
- Убрать любые fallback-ветки на отправку по `agent_name` без `agent_id`: при отсутствии `agent_id` в конфиге писать `ERROR` в лог и отдавать пользователю `error_fallback_message` / `notice`.

### 12.2. SDK: сохранение сообщений `operator` и `system`
- В HTTP-клиент SDK (`ai-runners`) добавить метод:
  `save_session_message(session_id: str, role: Literal["operator", "system"], content: str, correlation_id: str | None = None)`
- Метод отправляет `POST /sessions/{session_id}/messages` с JSON `{role, content, correlation_id}`.
- Предусмотреть безопасную обработку ошибок на уровне вызывающих хендлеров (best-effort): если запрос к `ai-runners` упал (сеть / 4xx / 5xx), залогировать `WARNING` с `session_id`, `role` и `correlation_id`, но **не прерывать** доставку ответа оператора пользователю.

### 12.3. Интеграция в `tg_universal_bot` и `web_chat_widget`
- **Сообщения `role="operator"`:** при пересылке ответа живого оператора из операторского чата/топика пользователю вызывать `save_session_message(session_id, role="operator", content=..., correlation_id=...)`.
- **Сообщения `role="system"`:** записывать ключевые события жизненного цикла эскалации через `save_session_message(session_id, role="system", content=..., correlation_id=...)`:
  - перевод диалога на оператора (эскалация);
  - отмена вызова оператора пользователем;
  - завершение диалога оператором (release);
  - автоматический возврат агенту по таймауту ожидания оператора.
- В `web_chat_widget` добавить аналогичное сохранение `system`-событий (например, старт/завершение эскалации или сброс сессии, если они есть в виджете).

### 12.3.1. Fix: маршрутизация ответов оператора в `tg_universal_bot`
- Причина бага: фильтр операторского хендлера требовал `message_thread_id`,
  поэтому в режиме единого чата (`use_forum_topics=False`) реплай на карточку
  тикета в `operator_chat_id` не распознавался как ответ оператора и
  обрабатывался клиентским хендлером (сообщение дублировалось обратно в
  операторский чат как `👤 Пользователь:`, пользователю не доставлялось).
- Исправления:
  - клиентские хендлеры ограничены фильтром `F.chat.type == ChatType.PRIVATE`;
  - операторский хендлер зарегистрирован первым в роутере;
  - в режиме единого чата ответ оператора определяется реплаем на карточку
    тикета или на пересланное сообщение пользователя;
  - номер активного тикета добавляется в префикс пересылки:
    `👤 Пользователь (Тикет #N): ...`;
  - для реплая в режиме единого чата `escalation_id` извлекается регуляркой
    `Тикет #(\d+)` из текста/подписи `reply_to_message`, после чего ищется
    активная (эскалированная) сессия по `escalation_id`; реплай на закрытый
    или чужой тикет игнорируется;
  - в режиме Forum Topics сохранён прежний поиск сессии по `message_thread_id`.

### 12.4. Тесты и проверка
1. AMQP: в `TaskRequest` передаётся `agent_id: int`, а при отсутствии `agent_id` задача в очередь не уходит.
2. SDK: unit-тест `save_session_message` (корректный URL `POST /sessions/{session_id}/messages`, тело запроса, обработка ошибок).
3. Хендлеры `tg_universal_bot` (и `web_chat_widget`):
   - ответ оператора сохраняется с `role="operator"`;
   - события эскалации / отмены / release / таймаута сохраняются с `role="system"`;
   - падение `save_session_message` не мешает пользователю получить ответ оператора.
4. Прогнать `make lint` и `make test`.
---

## Шаг 13. Исправление таймаута автозакрытия эскалации и `system`-события по всем переходам — **Выполнена**

Цель: не обрывать живой диалог с оператором через 30 минут после старта тикета, разделить уведомления при автозакрытии по причине (оператор не отвечал / диалог завершён по неактивности) и гарантировать запись `role="system"` во всех переходах эскалации.

### 13.1. Хранение активности и ответа оператора
- В `tg_bot.user_agent_sessions` (и `web_widget.chat_sessions`) добавлены поля:
  - `operator_replied_at: datetime | None` — время ответа оператора в текущей эскалации;
  - `last_activity_at: datetime | None` — время последней активности (старт эскалации, пересылка сообщения пользователя оператору, ответ оператора).
- Добавлены миграции Alembic с backfill `last_activity_at = escalation_activity_at`.
- `operator_replied_at` и `last_activity_at` сбрасываются при закрытии эскалации и при старте новой.

### 13.2. Логика автозакрытия
- Таймаут неактивности считается от `last_activity_at` (fallback — `escalation_activity_at`/`escalated_at`); активность пользователя и ответ оператора пересчитывают срок и переставляют таймер.
- Уведомление пользователю при автозакрытии:
  - оператор не отвечал: `timeout_release_notice` («Оператор сейчас не смог подключиться...»);
  - оператор отвечал: `timeout_release_notice_after_reply` («Диалог с оператором завершён из-за неактивности...»).
- В операторский чат/топик отправляется уведомление вида «Тикет #N автоматически закрыт по таймауту; диалог возвращён боту.».

### 13.3. `system`-события в `ai-runners`
- Все переходы эскалации пишут `save_session_message(session_id, role="system", content=..., correlation_id=f"escalation:{N}")` best-effort:
  - старт эскалации;
  - отмена вызова оператора пользователем;
  - ручное завершение оператором;
  - автозакрытие по таймауту (с разделением текста: ожидание подключения оператора vs неактивность после ответа оператора).
- Реплики оператора пишутся с `role="operator"` и тем же `correlation_id`.

### 13.4. Тесты и проверка
1. Автозакрытие без ответа оператора: текст «не смог подключиться», `system`-событие с `escalation:{N}`, поля очищены.
2. Автозакрытие после ответа оператора: обновление `operator_replied_at`/`last_activity_at`, таймаут от последней активности, текст о неактивности и соответствующее `system`-событие.
3. Сбой `save_session_message` при автозакрытии не мешает вернуть сессию ассистенту и уведомить пользователя.
4. Прогнать `make lint` и `make test`.

---

## Шаг 14. Сохранение сообщений пользователя в режиме эскалации (`role="user"`) — **Выполнена**

Цель: сохранять в истории `ai-runners` сообщения пользователя, отправленные во время активной эскалации (ветка пересылки оператору в обход вызова агента), через `POST /api/v1/sessions/{session_id}/messages`.

### 14.1. SDK
- В `ai_runner_client.http_client.AiRunnerClient.save_session_message` расширить тип `role`:
  `Literal["user", "operator", "system"]` (вместо `Literal["operator", "system"]`).
- Соответствующее расширение портов/рекордера (`SessionMessageWriter`, `SessionMessageRecorder`) при необходимости.

### 14.2. `tg_universal_bot`
- В `_forward_to_operator` (после или параллельно с успешной пересылкой сообщения пользователя в операторский чат во время активной эскалации) вызывать:
  `save_session_message(session_id, role="user", content=..., correlation_id=f"escalation:{escalation_id}")`.
- Не дублировать сообщение-инициатор, которое уже ушло в `POST /api/v1/agents/{agent_id}/run`: сохранять только последующие сообщения, обрабатываемые веткой эскалации и не запускающие агента.
- Ошибки обрабатывать best-effort: при сетевой/HTTP-ошибке логировать `WARNING` с `session_id`, `role="user"` и `correlation_id`, но **не прерывать** доставку сообщения оператору.
- Для вложений без текста (фото/файл/голос с подписью или без) сохранять `caption` либо краткую пометку типа вложения, чтобы не отправлять пустой `content` (и не получать `422` от валидации непустой строки).

### 14.3. `web_chat_widget`
- Проверить, есть ли в `web_chat_widget` аналогичная ветка пересылки сообщений посетителя во время эскалации в обход запуска агента; если да — добавить такой же best-effort вызов `save_session_message(..., role="user", ...)`.

### 14.4. Тесты и проверки
1. SDK: тест `save_session_message` с `role="user"`.
2. `tg_universal_bot`:
   - сообщение пользователя в режиме `ESCALATED` пересылается оператору и сохраняется в `ai-runners` с `role="user"` и `correlation_id="escalation:{N}"`;
   - сбой `save_session_message` не мешает пересылке сообщения в операторский чат;
   - сообщение-инициатор эскалации не сохраняется повторно со стороны бота.
3. Прогнать `make lint` и `make test`.

---

## Шаг 15. Сохранение форматирования сообщений при пересылке в обе стороны (`tg_universal_bot`) — **Выполнена**

Цель: сохранять форматирование сообщений (жирный, курсив, `code`, `pre`, ссылки, цитаты и т. д.) при пересылке в обе стороны — и от оператора пользователю, и от пользователя оператору в `tg_universal_bot` — с безопасным fallback на обычный экранированный текст при ошибке отправки HTML. В историю `ai-runners` по-прежнему сохраняется чистый `text` без HTML-тегов.

### 15.1. `services/tg_universal_bot/src/tg_universal_bot/formatting.py`
- Обновить обе функции, добавив необязательный keyword-only параметр `html_text: str | None = None`:
  - `format_operator_message(text: str, *, html_text: str | None = None) -> str`:
    ```python
    body = html_text if html_text else escape_html(text)
    return f"👩‍💼 <b>Оператор:</b> {body}"
    ```
  - `format_user_message(text: str, *, escalation_id: int | None = None, html_text: str | None = None) -> str`:
    ```python
    body = html_text if html_text else escape_html(text)
    if escalation_id is None:
        return f"👤 <b>Пользователь:</b> {body}"
    return f"👤 <b>Пользователь (Тикет #{escalation_id}):</b> {body}"
    ```
    (Префикс `Тикет #N` остаётся вне `body`, поэтому его парсинг в едином чате не затронется.)

### 15.2. Общий хелпер отправки HTML с fallback на обычный текст
- Вынести общий хелпер `send_html_with_fallback(...)` (например, в `handlers/_common.py`), не меняя `ports.py`.
- Fallback выполняется только при ошибках разметки/валидации HTML (`TelegramBadRequest`: `can't parse entities`, `unsupported start tag`, `unexpected end tag`, `message is too long`) и только если `html_message != plain_message`.
- При сетевых таймаутах, фатальных ошибках доставки (`chat not found`, `bot was blocked`, нехватка прав) и при отсутствии `html_text` исключение пробрасывается без повторной отправки.
- В `WARNING`-лог пишется только контекст (`service_code`, `session_id`, `escalation_id`, `thread_id`, направление) и текст ошибки, без полного текста сообщения.

### 15.3. `handlers/operator.py`
- Добавить `*, html_text: str | None = None` в `on_operator_message`, `on_operator_ticket_reply` и `_deliver_operator_reply` (пробросив его до `_deliver_operator_reply`).
- В `_deliver_operator_reply` заменить прямой вызов `self._gateway.send_html(...)` на `send_html_with_fallback(...)`:
  - `html_message=format_operator_message(text, html_text=html_text)`
  - `plain_message=format_operator_message(text)`
- В `self._messages.save_operator(...)` по-прежнему передавать обычный `text` (без HTML-тегов).
- Логику `touch_escalation` и перестановки таймера не менять.

### 15.4. `handlers/user.py`
- Добавить `*, html_text: str | None = None` в `on_message` и `_forward_to_operator`.
- В активном режиме в `ai-runners` по-прежнему отправлять только обычный `text` (не прокидывать HTML-теги в LLM).
- В режиме эскалации (`_forward_to_operator`) заменить прямой вызов `send_html(...)` на `send_html_with_fallback(...)`:
  - `html_message=format_user_message(text, escalation_id=..., html_text=html_text)`
  - `plain_message=format_user_message(text, escalation_id=...)`
  - сохранить текущий `thread_id` (Forum Topics / единый чат).
- В `save_user(...)` по-прежнему передавать обычный `text` без HTML-тегов.

### 15.5. `main.py`
- В `handle_operator_message` передавать `html_text=message.html_text` в оба вызова:
  - `operator_handlers.on_operator_message(topic_id, message.text, html_text=message.html_text)`
  - `operator_handlers.on_operator_ticket_reply(escalation_id, message.text, html_text=message.html_text)`
- В клиентском обработчике передавать `html_text=message.html_text` в `user_handlers.on_message(...)`.

### 15.6. Тесты и проверки
1. Unit-тесты `formatting.py`:
   - `format_operator_message` и `format_user_message` с `html_text` (без повторного экранирования, префиксы сохраняются);
   - без `html_text` и с `html_text=""` выполняется `escape_html(text)`.
2. Тесты в `tests/unit/test_tg_bot_handlers.py`:
   - **оператор → пользователь** (Forum Topics и реплай по `Тикет #N`): сообщение с `MessageEntity(type="code")` и спецсимволами (`<tag>`, `&`) уходит в `send_html` с `<code>...</code>` и `&lt;tag&gt;`, а в `save_operator` попадает чистый `text` без тегов;
   - **пользователь → оператор** (`ESCALATED`): форматированное сообщение уходит в `send_html` с `<b>Пользователь (Тикет #N):</b>` и `<code>...</code>`, а в сохранение истории попадает чистый `text`; в режиме `ACTIVE` в `ai-runners` уходит чистый `text`;
   - **fallback для обоих направлений**: первый вызов `send_html` падает с ошибкой парсинга HTML → пишется `WARNING`, второй вызов `send_html` получает `plain_message`, возвращается `message_id`, сохранение в историю по-прежнему получает чистый `text`;
   - **без лишнего повтора**: если `html_text` не передан (`html_message == plain_message`) либо ошибка не относится к форматированию (`bot was blocked` / `chat not found` / таймаут), повторной отправки не происходит и исключение пробрасывается.
3. Прогнать `make lint` и `make test`.

---

## Шаг 16. Сценарии агентов в SDK: HTTP-клиент, `DynamicScenarioManager` и hot-reload `agent.scenario_updated` — **Выполнена**

Цель: добавить в общий SDK `ai-runner-clients` клиентский метод получения сценариев по HTTP (`ETag`/`If-None-Match`), кэш-менеджер `DynamicScenarioManager` (симметричный `DynamicConfigManager`), обработку события `agent.scenario_updated` из RabbitMQ и интеграцию со стартом/перезагрузкой конфига в клиентских сервисах (`tg_universal_bot`, `web_chat_widget`).

Принципиальные ограничения:
- Обработчики сообщений/апдейтов пользователя (`aiogram`, веб-запросы) читают сценарий синхронно из памяти (`scenario_manager.get(agent_id)`) — 0 сетевых запросов на клик пользователя.
- При невалидном ответе API или сбое сети сохраняется предыдущая валидная версия сценария в памяти (как в `DynamicConfigManager`).
- Клиентские схемы сценариев должны быть устойчивы к появлению новых каналов в будущем (незнакомые ключи внутри `channels` игнорируются, а не роняют валидацию).
- В рамках этой задачи не переписывать UI-обработчики диалога на рендеринг узлов YAML (это следующий этап) — обеспечить полностью рабочий, протестированный слой хранения/синхронизации и проброс `DynamicScenarioManager` в сервисы.

### 16.1. Разведка репозитория
Изучить существующую реализацию:
- `AiRunnerClient` (метод `_request`, обработку HTTP-статусов `304`/`404`, ретраи, модели ответов);
- `DynamicConfigManager` (колбэки `_notify_reloaded`, обработку `ValidationError`, логирование);
- RabbitMQ-консьюмер событий `client.config_updated` (как задаются exchange, queue, routing key, десериализация событий и маршрутизация);
- как `tg_universal_bot` и `web_chat_widget` извлекают список доступных `agent_id` из `current_config` и управляют жизненным циклом менеджеров на старте и остановке приложения.

### 16.2. Pydantic-модели сценариев и событий в общем SDK
Добавить модуль моделей (например, `scenarios.py` рядом с моделями `AiRunnerClient`):
1. **Контракт HTTP-ответа `AgentScenarioResponse`:**
   - `agent_id: int`
   - `schema_version: int`
   - `content_hash: str`
   - `updated_at: datetime`
   - `scenario: AgentScenarioDefinition` (или `dict[str, Any]`, валидируемый в `AgentScenarioDefinition` внутри `DynamicScenarioManager` — по тому же принципу, как `ClientConfigResponse.config` валидируется в `DynamicConfigManager.refresh`, чтобы клиентский метод не падал на деталях схемы и менеджер мог безопасно оставить старую версию).
2. **Схемы графа (`AgentScenarioDefinition`):**
   - Отразить каноническую схему из `ai-runners`: `version: Literal[1]`, `entry: str`, `nodes: dict[str, ScenarioNode]` (`MenuNode`, `InputNode`, `MessageNode`, `BuiltinFlowNode`), `MenuButton`, блоки `channels.telegram` и `channels.web`.
   - Для контейнера `channels` (и неизвестных будущих каналов) использовать `extra="ignore"`, чтобы добавление, например, `channels.max` на сервере не ломало существующих клиентов.
   - Добавить удобный вспомогательный метод/структуру `CachedAgentScenario(agent_id, schema_version, content_hash, updated_at, scenario)`.
3. **Схема события RabbitMQ `AgentScenarioUpdatedEvent`:**
   - `event: Literal["agent.scenario_updated"]`
   - `agent_id: int`
   - `is_active: bool`
   - `content_hash: str | None = None`
   - `updated_at: datetime`

### 16.3. Метод `AiRunnerClient.get_agent_scenario`
Добавить в `AiRunnerClient` метод:
```python
async def get_agent_scenario(
    self,
    agent_id: int,
    *,
    etag: str | None = None,
) -> ScenarioFetchResult:
```
Поведение:
- Делает `GET {API_PREFIX}/agents/{agent_id}/scenario` с заголовком `If-None-Match: f'"{etag}"'` (если `etag` передан).
- Корректно различает 3 штатных HTTP-ответа (не считая `304` и `404` ошибками для ретраев):
  - `200 OK` → `ScenarioFetchResult(status="ok", data=AgentScenarioResponse.model_validate(response.json()))` (если сервер вернул `ETag`, `content_hash` берётся из тела ответа);
  - `304 Not Modified` → `ScenarioFetchResult(status="not_modified", data=None)`;
  - `404 Not Found` → `ScenarioFetchResult(status="not_found", data=None)`.
- Сетевые ошибки и `5xx` обрабатываются стандартным механизмом ретраев `_request` и пробрасываются наверх, чтобы `DynamicScenarioManager` залогировал сбой и сохранил старую валидную версию.

### 16.4. `DynamicScenarioManager` в общем SDK
Создать класс `DynamicScenarioManager` рядом с `DynamicConfigManager` в том же стиле логирования и типизации:
- Хранит в памяти:
  - `_tracked_agent_ids: set[int]` — актуальный набор агентов, обслуживаемых сервисом;
  - `_scenarios: dict[int, CachedAgentScenario]` — кэш валидных сценариев по `agent_id`;
  - пер-агентные `asyncio.Lock` (или один `asyncio.Lock` на операции обновления по `agent_id`), чтобы параллельные `sync_agents` и события из RabbitMQ не перезаписали свежее состояние старым.
- **Синхронное чтение из RAM (для хендлеров):**
  - `get(self, agent_id: int) -> CachedAgentScenario | None` — возвращает запись из `_scenarios` без I/O.
- **Обновление одного агента `async def refresh_agent(self, agent_id: int) -> CachedAgentScenario | None`:**
  - Передаёт текущий `etag = cached.content_hash` (если агент уже в кэше) в `self._client.get_agent_scenario(agent_id, etag=etag)`.
  - `status == "not_modified"` → ничего не меняет, возвращает текущий кэш.
  - `status == "not_found"` → удаляет `agent_id` из `_scenarios` (если был), логирует `INFO` (`scenario removed or absent`), возвращает `None`.
  - `status == "ok"` → валидирует `data.scenario` в `AgentScenarioDefinition`:
    - при `ValidationError` → логирует `logger.exception("invalid scenario received, keeping previous valid version", extra={...})` и **оставляет предыдущую версию в `_scenarios`**;
    - при успехе → сохраняет новый `CachedAgentScenario` в `_scenarios`, логирует `INFO` (`scenario reloaded`) и вызывает зарегистрированные `on_updated` колбэки (если подключены).
  - При HTTP/сетевом исключении → логирует `logger.warning` / `logger.exception` и **сохраняет предыдущую валидную версию** (не роняет синхронизацию остальных агентов).
- **Синхронизация списка агентов `async def sync_agents(self, agent_ids: Iterable[int]) -> None`:**
  - Обновляет `_tracked_agent_ids = set(agent_ids)`.
  - Удаляет из `_scenarios` агентов, которых больше нет в `_tracked_agent_ids`.
  - Для каждого `agent_id` из `_tracked_agent_ids` вызывает `refresh_agent(agent_id)` (уже загруженные агенты уйдут с `If-None-Match` и мгновенно получат `304`, если ничего не менялось; сбой одного агента не прерывает загрузку остальных).
- **Обработка события RabbitMQ `async def handle_event(self, event: AgentScenarioUpdatedEvent) -> None`:**
  - Если `event.agent_id not in self._tracked_agent_ids` → игнорирует (`logger.debug`).
  - Если `not event.is_active` → сразу удаляет `event.agent_id` из `_scenarios` без HTTP-запроса и логирует `INFO`.
  - Если у закэшированного сценария `content_hash == event.content_hash` (и `event.content_hash is not None`) → пропускает без HTTP-запроса (`logger.debug`).
  - Иначе → вызывает `await self.refresh_agent(event.agent_id)`.

### 16.5. Подписка на `agent.scenario_updated` в RabbitMQ
- Проверить реализацию консьюмера `client.config_updated` в SDK / сервисах и настройку привязки очереди к exchange `rabbitmq_clients_config_exchange`.
- Добавить подписку на routing key события `agent.scenario_updated` (точно такой же, какой задан в `ai-runners` в Плане 1 — сверить тип exchange и binding!).
- При получении сообщения:
  - валидировать payload через `AgentScenarioUpdatedEvent`; при ошибке валидации логировать `WARNING` и подтверждать/не ронять консьюмер;
  - передавать событие в `await scenario_manager.handle_event(event)`.

### 16.6. Интеграция в сервисы (`tg_universal_bot` и `web_chat_widget`)
1. **`tg_universal_bot`:**
   - Создать экземпляр `DynamicScenarioManager(client=ai_runner_client)`.
   - Подключить к `DynamicConfigManager` через механизм `_notify_reloaded` (существующий хук или добавление колбэка): при каждой загрузке/перезагрузке конфига извлекать актуальный список `agent_id` (из `available_agents` / `default_agent_id` в конфиге бота) и вызывать `await scenario_manager.sync_agents(agent_ids)`.
   - Убедиться, что на старте бота первый `config_manager.refresh()` автоматически прогревает `scenario_manager` до начала приёма апдейтов (или сразу на старте).
   - Подключить RabbitMQ-подписку `agent.scenario_updated` к `scenario_manager.handle_event`.
   - Пробросить `scenario_manager` (или `get_scenario` через порт/зависимость) в слой хендлеров без нарушения чистой архитектуры и без изменения текущего поведения AI-чата (в хендлерах пока только доступность зависимости / точка расширения для следующего этапа рендеринга).
2. **`web_chat_widget`:**
   - Проверить, как `web_chat_widget` использует `DynamicConfigManager` и RabbitMQ.
   - Если у него есть серверная часть на том же SDK — подключить `DynamicScenarioManager` по той же схеме (`sync_agents` из `_notify_reloaded` + подписка на `agent.scenario_updated`) и проверить, нужен ли тонкий endpoint отдачи кэшированного сценария во фронтенд виджета (если нужен прямо сейчас — добавить, если фронтенд пока не трогаем — отметить в отчёте).

### 16.7. Тесты и проверки
- Unit-тесты `AiRunnerClient.get_agent_scenario`:
  - `200 OK` с `AgentScenarioResponse` и передачей заголовка `If-None-Match` при заданном `etag`;
  - `304 Not Modified` → `status="not_modified"`, без ретраев;
  - `404 Not Found` → `status="not_found"`, без ретраев.
- Unit-тесты `DynamicScenarioManager`:
  - `sync_agents` загружает сценарии для новых `agent_id`, удаляет убранных агентов и не падает целиком, если один из агентов вернул ошибку;
  - `get(agent_id)` возвращает сценарий синхронно из памяти;
  - `304 Not Modified` сохраняет существующий кэш;
  - `404 Not Found` удаляет сценарий из кэша;
  - `ValidationError` или сетевая ошибка при обновлении **сохраняют предыдущую валидную версию**;
  - неизвестный канал в блоке `channels` (например, `channels.new_channel`) не ломает валидацию;
  - `handle_event`: чужой `agent_id` игнорируется (0 HTTP-запросов); `is_active=False` удаляет кэш без HTTP; совпадающий `content_hash` пропускается без HTTP; новый `content_hash` запускает `refresh_agent`.
- Тест связки `DynamicConfigManager` → `_notify_reloaded` → `DynamicScenarioManager.sync_agents` и тест RabbitMQ-консьюмера на `agent.scenario_updated` (включая битый payload).
- Прогнать `make lint` (`ruff check`, `ruff format --check`, `mypy`) и `make test`.
- В итоговом отчёте указать: подтверждение совпадения routing key с `ai-runners`, как `tg_universal_bot` извлекает `agent_id` для `sync_agents` и статус интеграции в `web_chat_widget`.

---

## Шаг 17. Исполнение и рендеринг единых YAML-сценариев (`menu`, `input`, `message` и fallback для `builtin_flow`) — **Выполнена**

Цель: реализовать исполнение и рендеринг единых YAML-сценариев поверх уже готового `DynamicScenarioManager` в `ai-runner-clients`:
1) общий канало-независимый движок `ScenarioEngine` в SDK;
2) интеграцию и рендерер в `tg_universal_bot`;
3) интеграцию (бэкенд + фронтенд) в `web_chat_widget`.

Принципиальные ограничения:
- Агенты без активного сценария (`scenario_manager.get(agent_id) is None`) работают на 100% как раньше (полная обратная совместимость).
- Во время активной эскалации (`ESCALATED`) сценарий НЕ перехватывает сообщения пользователя — они по-прежнему идут оператору.
- При кликах и сообщениях пользователя сетевые запросы за сценарием не выполняются — чтение идёт синхронно из `scenario_manager.get(agent_id)`.
- Не выдумывать несуществующие HTTP-эндпоинты в `ai-runners`: сначала проверить, что уже есть в `AiRunnerClient`.

### 17.1. Разведка репозитория
Перед началом реализации проверить:
1. Модели сценариев и `DynamicScenarioManager` в общем SDK (точные имена классов `AgentScenarioDefinition`, `MenuNode`, `InputNode`, `MessageNode`, `BuiltinFlowNode`, `CachedAgentScenario`).
2. `tg_universal_bot`:
   - как хранится состояние сессии (`SessionRepository` / Redis / SQLite / память) и как устроен выбор агента, `/start`, `UserHandlers`, `ports.py`, `formatting.py`, `send_html_with_fallback`;
   - как реализована эскалация со стороны бота и есть ли в `AiRunnerClient` метод клиентской эскалации (или эскалация сейчас создаётся только при ответе `ai-runners` на запуск агента).
3. `web_chat_widget`:
   - структуру бэкенда (FastAPI-роуты, хранение сессий, WebSocket/HTTP-транспорт) и фронтенда (JS/TS, шаблоны, стили, сборка, существующие тесты).
4. Зависимости проекта (есть ли `phonenumbers` / `phonenumberslite` в `ai-runner-clients`).

### 17.2. Канало-независимый движок `ScenarioEngine` в общем SDK
Создать чистый модуль (например, `scenario_engine.py`) без зависимостей от `aiogram`, `FastAPI` и БД.
1. **Состояние выполнения `ScenarioState` (Pydantic-модель, легко сериализуемая в JSON для Redis/SQLite/памяти):**
   - `agent_id: int`
   - `scenario_hash: str`
   - `current_node_id: str`
   - `variables: dict[str, str] = Field(default_factory=dict)`
   - `step_seq: int = 0` (инкрементируется на каждом переходе; нужен для защиты от повторных/устаревших кликов по старым кнопкам).
2. **Шаги рендеринга (выход движка `ScenarioStepResult`):**
   - `state: ScenarioState | None` (`None`, если сценарий завершился или передал управление в AI-чат / эскалацию);
   - `steps: list[RenderStep]`, где `RenderStep` (discriminated union):
     - `ShowMessageStep(kind="message", text: str, channels: ...)`
     - `ShowMenuStep(kind="menu", node_id: str, step_seq: int, text: str, buttons: list[RenderedButton], channels: ...)`
     - `AskInputStep(kind="input", node_id: str, step_seq: int, text: str, input_type: InputType, required: bool, can_cancel: bool, channels: ...)`
     - `InputErrorStep(kind="input_error", text: str)` (оставляет `current_node_id` прежним)
   - `terminal_action: TerminalAction | None`:
     - `StartAiChatAction(kind="start_ai_chat", variables: dict[str, str])`
     - `EscalateAction(kind="escalate", reason: str, urgency: str, variables: dict[str, str])`
3. **Методы `ScenarioEngine`:**
   - `start(cached: CachedAgentScenario, *, channel: ChannelType, supported_flows: set[str] | None = None) -> ScenarioStepResult`
   - `on_button_click(cached: CachedAgentScenario, state: ScenarioState, button_id: str, *, channel: ChannelType, supported_flows: set[str] | None = None) -> ScenarioStepResult`
   - `on_input(cached: CachedAgentScenario, state: ScenarioState, value: str, *, channel: ChannelType, supported_flows: set[str] | None = None) -> ScenarioStepResult`
   - `on_cancel(cached: CachedAgentScenario, state: ScenarioState, *, channel: ChannelType, supported_flows: set[str] | None = None) -> ScenarioStepResult`
4. **Правила исполнения узлов (общие для всех каналов):**
   - **Фильтрация видимости кнопок:** для `MenuNode` оставлять только кнопки, подходящие под `channel` с учётом `only_channels` и `exclude_channels`. Если после фильтрации в `MenuNode` не осталось ни одной кнопки (краевой случай) — логировать `WARNING`, завершать сценарий и возвращать `StartAiChatAction`.
   - **Безопасная подстановка переменных (`{var_name}`):** в полях `text` (узлов `menu`/`input`/`message`) и `reason` (для `escalate`) подставлять собранные значения `state.variables` через regex `r"\{([a-z][a-z0-9_]{0,63})\}"` (НЕ через `str.format`, чтобы исключить `KeyError` и инъекцию атрибутов). Неизвестные плейсхолдеры оставлять без падения.
   - **Цепочки `MessageNode` и защита от циклов:** если узел `message` имеет `next`, движок добавляет `ShowMessageStep` в `steps` и сразу переходит к следующему узлу в рамках одного вызова (с лимитом `MAX_CHAIN_HOPS = 10`; при превышении — `WARNING`, прерывание цепочки и переход в `StartAiChatAction`).
   - **Завершение `MessageNode`:**
     - `action == "start_ai_chat"` → `state=None`, `terminal_action=StartAiChatAction`;
     - `action == "escalate"` → `state=None`, `terminal_action=EscalateAction(reason=..., urgency=node.urgency or "normal", variables=...)`;
     - `action == "none"` и `next is None` → `state=None`, `terminal_action=StartAiChatAction` (пользователь не застревает в тупике).
   - **Валидация `InputNode`:**
     - обрезать внешние пробелы; если `required=True` и значение пустое → `InputErrorStep` (использовать `node.error_text` или понятный дефолт под `input_type`);
     - `phone`: валидация через `phonenumbers` (если уже есть в зависимостях) либо аккуратная проверка (10–15 цифр после очистки `+`, пробелов, скобок, дефисов; нормализация `8XXXXXXXXXX` → `+7XXXXXXXXXX` при 11 цифрах);
     - `email`: базовая проверка формата `local@domain.tld`;
     - `date`: разбор распространённых форматов (`YYYY-MM-DD`, `DD.MM.YYYY`);
     - `number`: проверка, что это число (`int`/`float`, с поддержкой запятой как разделителя);
     - если задан `validation_regex` — дополнительная проверка `re.fullmatch` / `re.search` (зафиксировать выбор в тестах и докстринге).
     - При успехе сохранить значение в `state.variables[node.save_as]` и перейти в `node.next`.
     - В `on_cancel`: если у `InputNode` задан `cancel_next` — перейти в `cancel_next`; иначе проигнорировать или вернуть `InputErrorStep`.
   - **Обработка `BuiltinFlowNode` (graceful degradation):**
     - если `node.flow` нет в `supported_flows` (на этом этапе `supported_flows` пуст для обоих каналов) — логировать `WARNING` и применять `node.unsupported_fallback`:
       - `"start_ai_chat"` → `state=None`, `StartAiChatAction`;
       - `"escalate"` → `state=None`, `EscalateAction`;
       - `"skip"` → переход на `node.on_cancel`.
   - **Обновление сценария на лету (`scenario_hash` изменился):**
     - если `state.current_node_id` отсутствует в обновлённом `cached.scenario.nodes` — сбросить состояние и стартовать заново с `entry` (либо перевести в AI-чат, если `cached is None`), без исключений.

### 17.3. Интеграция и рендерер в `tg_universal_bot`
Сохранять текущую чистую архитектуру (`ports.py` / Telegram-адаптер / `handlers/` / `formatting.py`, без импорта `aiogram` внутрь `handlers/`):
1. **Хранение `ScenarioState`:**
   - Сохранять `ScenarioState | None` в существующем `SessionRepository` (в привязке к сессии/чату, тем же способом, что и текущие поля сессии — Redis/SQLite/in-memory). При смене агента или сбросе сессии сбрасывать `ScenarioState`.
2. **Расширение `ports.py` и Telegram-адаптера (минимальные нейтральные DTO для клавиатур):**
   - Добавить нейтральные DTO (без `aiogram` в `ports.py`), например `InlineButtonSpec(text, callback_data=None, url=None, web_app_url=None)`, `ReplyButtonSpec(text, request_contact=False)` и метод(ы) отправки сообщения с клавиатурой / удаления reply-клавиатуры (`remove_reply_keyboard=True`) + `answer_callback_query(callback_id, text=None)`.
   - Для текста использовать безопасное экранирование (`escape_html`) и `send_html_with_fallback`.
3. **Рендеринг узлов в Telegram:**
   - `ShowMessageStep`: отправка текста (если ранее была показана reply-клавиатура и далее не идёт reply-меню/input — отправить `ReplyKeyboardRemove`).
   - `ShowMenuStep`:
     - `channels.telegram.layout == "inline"` (по умолчанию): группировать кнопки по `channels.telegram.columns` (1..8).
     - для `action == "open_url"`: если `channels.telegram.open_as == "web_app"` → `WebAppInfo(url=...)`, иначе обычная URL-кнопка `url=...`;
     - для остальных кнопок (`next`, `start_ai_chat`, `escalate`): **защита от лимита 64 байт `callback_data`** — использовать короткий формат `sc:{step_seq}:{btn_index}` (индекс в отфильтрованном списке кнопок текущего `MenuNode`). Это гарантированно укладывается в ~15 байт при любых длинах `node_id`/`button_id` и автоматически отсекает клики по устаревшим меню (`step_seq != state.step_seq` → `answer_callback_query("Меню обновилось, выберите актуальный вариант")`).
     - `channels.telegram.layout == "reply"`: `ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)` с разбивкой по `columns`. (Кнопки `open_url` в reply-клавиатуре Telegram невозможны — если в reply-меню встретилась `open_url`, вывести ссылку текстом или переключить это меню на inline с `WARNING` в лог.)
   - `AskInputStep`:
     - если `input_type == "phone"` и `channels.telegram.offer_contact_button == True`: показать `ReplyKeyboardMarkup` с `KeyboardButton(text=contact_button_text or "Отправить номер телефона", request_contact=True)` (+ кнопка «Отмена», если `can_cancel=True`);
     - иначе, если `can_cancel=True`: показать inline-кнопку «Отмена» (`callback_data=f"sc_cancel:{step_seq}"`).
   - `InputErrorStep`: отправить текст ошибки, сохранив текущую клавиатуру/ожидание ввода.
4. **Маршрутизация в `main.py` и `UserHandlers`:**
   - **Точки входа в сценарий:**
     - `/start` (в single-режиме — сразу для агента по умолчанию; в multi-режиме — после выбора агента пользователем);
     - новая команда `/menu` (в режиме не-`ESCALATED`): если у текущего агента есть активный сценарий — запускает его с `entry`; если нет — сообщает, что у ассистента нет меню, и оставляет в AI-чате.
   - **Обработка `callback_query` с префиксом `sc:` / `sc_cancel:`:**
     - всегда вызывать `answer_callback_query` (чтобы убрать спиннер в Telegram);
     - если сессия в `ESCALATED` или `ScenarioState` отсутствует / `step_seq` не совпал — вежливое уведомление без изменения состояния;
     - иначе восстановить `button_id` по `btn_index` из отфильтрованных кнопок текущего узла, вызвать `ScenarioEngine.on_button_click` (или `on_cancel`), сохранить новое `ScenarioState`, отрендерить `steps` и обработать `terminal_action`.
   - **Обработка `message.contact` и `message.text`:**
     - если сессия в `ESCALATED` → существующая ветка пересылки оператору (без изменений);
     - если `ScenarioState` активен:
       - текущий узел `InputNode`: при `message.contact` (для `phone`) брать `message.contact.phone_number`; при тексте «Отмена» (если `can_cancel`) вызывать `on_cancel`; иначе вызывать `on_input(text)`;
       - текущий узел `MenuNode` с `layout == "reply"`: сопоставить текст кнопки с `button_id` и вызвать `on_button_click`; если текст не совпал ни с одной кнопкой — напомнить выбрать вариант с клавиатуры (или подсказать `/menu`);
       - текущий узел `MenuNode` с `layout == "inline"`: если пользователь ввёл свободный текст вместо нажатия кнопки — вежливо напомнить выбрать пункт меню выше (или написать `/menu` для возврата), не ломая состояние.
     - если `ScenarioState is None` → обычный AI-чат через `ai-runners` (без изменений).

### 17.4. Интеграция и рендерер в `web_chat_widget`
1. **Бэкенд `web_chat_widget`:**
   - Хранить `ScenarioState | None` рядом с состоянием веб-сессии (в том же хранилище, которое уже использует `web_chat_widget`).
   - При старте новой сессии / открытии виджета (или по явному эндпоинту/команде `reset_menu`): если у агента виджета есть активный сценарий в `scenario_manager` — запустить `ScenarioEngine.start(..., channel="web")` и вернуть клиенту структурированный UI-ответ:
     ```json
     {
       "mode": "scenario",
       "messages": [{"role": "assistant", "text": "..."}],
       "menu": {
         "step_seq": 1,
         "layout": "chips",
         "buttons": [
           {"id": "book", "text": "Записаться", "kind": "action"},
           {"id": "cabinet", "text": "Личный кабинет", "kind": "open_url", "url": "https://...", "target": "_blank"}
         ]
       },
       "input": null,
       "has_scenario": true
     }
     ```
     (При `AskInputStep` возвращать `"input": {"step_seq": 2, "input_type": "phone", "required": true, "can_cancel": true}`, `"menu": null`; при переходе в AI-чат — `"mode": "ai_chat"`, `"menu": null`, `"input": null`.)
   - Обработать действия от виджета (через новые тонкие роуты или расширение существующего протокола сообщений виджета — выбрать самый естественный для текущей архитектуры `web_chat_widget` вариант):
     - клик по кнопке (`button_id`, `step_seq`) → `ScenarioEngine.on_button_click(..., channel="web")`;
     - отправка ввода в режиме `input` → `ScenarioEngine.on_input(..., channel="web")`;
     - отмена ввода → `ScenarioEngine.on_cancel(..., channel="web")`;
     - возврат в главное меню (кнопка «Меню» в шапке/футере виджета, если `has_scenario=true` и сессия не `ESCALATED`) → `ScenarioEngine.start(...)`.
   - Если сессия в `ESCALATED` или `ScenarioState is None` — существующее поведение виджета не меняется.
2. **Фронтенд `web_chat_widget`:**
   - Рендер меню по `menu.layout`:
     - `"chips"` — компактные кнопки-чипсы под сообщением с переносом (`flex-wrap`);
     - `"buttons"` — кнопки на ширину карточки / в сетке;
     - `"list"` — вертикальный список пунктов.
   - Кнопки `kind == "open_url"`: рендерить как `<a href="..." target="_blank|_self" rel="noopener noreferrer">` (проверять, что URL начинается с `http://` или `https://`).
   - При клике по action-кнопке: сразу дизейблить группу кнопок (защита от двойного клика), добавлять текст выбранной кнопки как пузырь пользователя в ленту чата и отправлять запрос на бэкенд.
   - Для `input`-шага: переключать `type` поля ввода (`phone` → `tel`, `email` → `email`, `date` → `date`, `number` → `number`, `text` → `text`), показывать кнопку «Отмена» при `can_cancel: true`, возвращать `type="text"` после завершения шага.
   - Безопасность: все тексты сообщений и подписи кнопок вставлять строго через `textContent` (никакого сырого `innerHTML` для пользовательского/YAML-контента — защита от XSS).
   - Если `has_scenario == true` и режим не `escalated`, показать аккуратную кнопку «Меню» для возврата в начало сценария.

### 17.5. Обработка терминальных действий (`start_ai_chat` и `escalate`)
- **`StartAiChatAction`:**
  - Сбросить `ScenarioState = None` (в Telegram — убрать reply-клавиатуру, если была).
  - Если перед `StartAiChatAction` в `steps` уже было `ShowMessageStep` — просто вывести его; если `steps` пустой (клик прямо по кнопке «Задать вопрос ассистенту») — отправить короткое приглашение вроде «Задайте ваш вопрос, я постараюсь помочь.».
- **`EscalateAction`:**
  - Сформировать сводку `summary` из `action.variables` (например, `client_phone: +79991234567`, если были собраны поля в `input`-шагах) и передать `action.reason`, `action.urgency` и `summary`.
  - Проверить на шаге 17.1, как именно сейчас инициируется эскалация в `tg_universal_bot` и `web_chat_widget`:
    - если в `AiRunnerClient` / `ai-runners` уже есть HTTP-метод для создания эскалации от клиента — вызвать его и запустить стандартный перевод сессии в `ESCALATED` (создание тикета в чате операторов / смена статуса);
    - если прямого HTTP-эндпоинта создания эскалации в `ai-runners` пока нет — **не выдумывать несуществующий URL**: сделать явный адаптер/порт для `EscalateAction`, в котором либо используется существующий локальный путь эскалации (если он самодостаточен), либо (если без записи в `ai-runners` тикет невозможен) явно зафиксировать это в коде (`TODO` + безопасный fallback с передачей сформированного запроса/причины в агента или уведомлением) и подробно описать в итоговом отчёте, какой минимальный эндпоинт нужен в `ai-runners`.

### 17.6. Тесты и проверки
1. **Unit-тесты `ScenarioEngine` (SDK):**
   - `start` на `menu`, `input`, `message` (включая цепочку `message -> message -> menu` и защиту от бесконечного цикла > 10 переходов);
   - фильтрация `only_channels` и `exclude_channels` отдельно для `"telegram"` и `"web"` (плюс краевой случай, когда все кнопки отфильтрованы);
   - переходы `menu -> input -> message -> escalate` с подстановкой `{save_as}` в `text` и `reason` (и защита от неизвестного плейсхолдера `{missing}` / `{0.__class__}`);
   - валидация всех `input_type` (`text`, `phone`, `email`, `date`, `number`), `required=True/False`, `validation_regex`, `error_text`, `cancel_next`;
   - `builtin_flow` при пустом `supported_flows` для всех 3 режимов `unsupported_fallback` (`start_ai_chat`, `escalate`, `skip`);
   - горячее обновление сценария с исчезнувшим `current_node_id` (graceful перезапуск с `entry`, без падения).
2. **Unit-тесты `tg_universal_bot`:**
   - `/start` и `/menu` при наличии и отсутствии сценария (обратная совместимость агентов без сценария);
   - рендеринг inline-меню (разбивка по `columns`, `open_url` как `url` и как `web_app`, длина `callback_data` <= 64 байт даже при длинных `node_id`/`button_id`);
   - защита от устаревшего `callback_data` (`step_seq` не совпал) и обязательный вызов `answer_callback_query`;
   - рендеринг reply-меню и выбор пункта текстом;
   - `input[phone]` с `offer_contact_button=True`, приём `message.contact.phone_number` и снятие reply-клавиатуры;
   - `ESCALATED` сессия игнорирует сценарий и пересылает сообщения оператору;
   - переход по `start_ai_chat` очищает `ScenarioState` и передаёт следующее сообщение в `ai-runners`.
3. **Тесты `web_chat_widget`:**
   - бэкенд-тесты жизненного цикла сценария (`init/start`, `button_click`, `input` с ошибкой и успехом, `cancel`, `start_ai_chat`, возврат в меню, отсутствие сценария, `ESCALATED`);
   - если в `web_chat_widget` настроены фронтенд-тесты/линтер — обновить и прогнать их тоже.
4. Прогнать `make lint` (`ruff check`, `ruff format --check`, `mypy`) и `make test`.
5. В итоговом отчёте указать:
   - где хранится `ScenarioState` в `tg_universal_bot` и `web_chat_widget`;
   - как реализован `EscalateAction` (достаточно ли текущих эндпоинтов `ai-runners` или нужен отдельный `POST /api/v1/sessions/{session_id}/escalate`);
   - как вручную проверить оба канала на тестовом YAML-сценарии.

---

## Шаг 18. Прямой эндпоинт эскалации `POST /api/v1/sessions/{session_id}/escalate` вместо обходного `run_agent` — **Запланировано**

Цель: перевести клиентскую эскалацию из YAML-сценариев (`_escalate_from_scenario` в `tg_universal_bot` и `web_chat_widget`) с временного обходного пути через `run_agent` / `RunResponse.escalated` на прямой эндпоинт `POST /api/v1/sessions/{session_id}/escalate` в `ai-runners`, убрав `TODO(ai-runners)` и `build_escalation_prompt`.

### 18.1. Разведка репозитория
Проверить текущую реализацию:
- `AiRunnerClient` в `libs/ai_runner_client` (как реализованы `POST`-методы вроде `save_session_message` и `release_session`, обработка ошибок и ретраев);
- `_escalate_from_scenario`, `build_escalation_prompt` и пометки `TODO(ai-runners)` в `libs/ai_runner_client`, `services/tg_universal_bot` и `services/web_chat_widget`;
- как именно в `tg_universal_bot` и `web_chat_widget` сейчас выполняется перевод в `ESCALATED` после получения `RunResponse.escalated` (создание тикета в чате операторов / топике форума, сохранение `escalation_id` в локальной БД, запуск таймера ожидания, отправка уведомления пользователю / WebSocket-кадра виджету).

### 18.2. SDK (`libs/ai_runner_client`)
1. Добавить Pydantic-модели нового эндпоинта:
   - `EscalateSessionRequest`: `agent_id: int`, `reason: str`, `urgency: Literal["low", "normal", "high", "critical"] = "normal"`, `summary: str = ""`;
   - `EscalateSessionResponse`: `escalation_id: int`, `session_id: str`, `agent_id: int`, `status: str`, `reason: str`, `urgency: str`, `summary: str`, `created_at: datetime`, `already_escalated: bool = False`.
2. Добавить метод в `AiRunnerClient`:
   ```python
   async def escalate_session(
       self,
       session_id: str,
       *,
       agent_id: int,
       reason: str,
       urgency: str = "normal",
       summary: str = "",
   ) -> EscalateSessionResponse:
   ```
   - Делает `POST {API_PREFIX}/sessions/{session_id}/escalate`.
   - Принимает как `201 Created`, так и `200 OK` (`already_escalated=True`).
3. Заменить `build_escalation_prompt(action)` на чистый хелпер форматирования сводки для оператора `format_escalation_summary(action: EscalateAction) -> str`:
   - при непустых `action.variables` формирует читаемую сводку `key: value` без инструкций для LLM;
   - при отсутствии переменных возвращает `""`;
   - старый `build_escalation_prompt` удалить, если он больше нигде не используется.

### 18.3. `tg_universal_bot`
Обновить `_escalate_from_scenario` (и при необходимости порт/адаптер клиента):
- Вместо `run_agent(build_escalation_prompt(...))` вызывать `escalate_session(session_id, agent_id=..., reason=action.reason, urgency=action.urgency, summary=format_escalation_summary(action))`.
- `run_agent` при `EscalateAction` не вызывается.
- Использовать `EscalateSessionResponse` в той же логике открытия эскалации, что и для `RunResponse.escalated`:
  - очистить `scenario_state` (`set_scenario_state(..., None)`);
  - если `response.already_escalated` и локальная сессия уже в `ESCALATED` с тем же `escalation_id` — не создавать дубль тикета;
  - иначе перевести локальную сессию в `ESCALATED`, создать тикет в операторском чате / топике форума (с `escalation_id`, `reason`, `urgency`, `summary`), поставить таймер автовозврата и отправить пользователю сообщение о подключении оператора (сняв reply-клавиатуру, если она была активна).
- При сбое HTTP-вызова `escalate_session` (сеть / `5xx` / `4xx`):
  - залогировать ошибку (`logger.exception` / `logger.warning` с `session_id`, `agent_id`);
  - очистить `scenario_state` и отправить пользователю вежливое сообщение об ошибке подключения оператора; локальную сессию в `ESCALATED` не переводить.
- Удалить комментарий `TODO(ai-runners)`.

### 18.4. `web_chat_widget`
Обновить `_escalate_from_scenario` аналогично:
- Вместо `run_agent(...)` вызывать `escalate_session(...)` с `reason`, `urgency` и `format_escalation_summary(action)`; `run_agent` при `EscalateAction` не вызывается.
- Очистить `scenario_state`, перевести локальную веб-сессию в `ESCALATED` с полученным `escalation_id` (с учётом `already_escalated`, без дублей) и отправить на фронтенд штатный WebSocket-кадр перевода на оператора; `widget.js` при этом скрывает меню/кнопки сценария и сбрасывает `type` поля ввода в `text`.
- При ошибке вызова `escalate_session` залогировать ошибку, очистить `scenario_state`, отправить пользователю сообщение об ошибке подключения оператора, не переводя локальную сессию в `ESCALATED`.
- Удалить комментарий `TODO(ai-runners)`.

### 18.5. Тесты и проверки
1. Unit-тесты SDK (`AiRunnerClient.escalate_session`):
   - `201 Created` → `EscalateSessionResponse(..., already_escalated=False)`;
   - `200 OK` → `EscalateSessionResponse(..., already_escalated=True)`;
   - корректная сериализация `agent_id`, `reason`, `urgency`, `summary` и тест `format_escalation_summary` (с переменными и без них).
2. Тесты `test_tg_bot_scenarios.py`:
   - `EscalateAction` из YAML вызывает `escalate_session` (с `reason`, `urgency` и отформатированной сводкой переменных) и не вызывает `run_agent`;
   - создаётся тикет в операторском чате с `escalation_id`, `scenario_state` очищается, локальная сессия в `ESCALATED`, reply-клавиатура снимается;
   - кейс `already_escalated=True` не плодит дубль тикета;
   - кейс ошибки `escalate_session` не переводит локальную сессию в `ESCALATED` и отправляет пользователю сообщение об ошибке.
3. Тесты `test_web_widget.py`:
   - `EscalateAction` вызывает `escalate_session` и не вызывает `run_agent`;
   - веб-сессия переходит в `ESCALATED`, `scenario_state` очищается, клиенту уходит корректный WS-кадр;
   - кейс ошибки `escalate_session` обрабатывается безопасно.
4. Проверить, что в репозитории не осталось неиспользуемого `build_escalation_prompt` и устаревших `TODO(ai-runners)` по этому эндпоинту.
5. Прогнать `make lint` (`ruff check`, `ruff format --check`, `mypy libs services`) и `make test`.
