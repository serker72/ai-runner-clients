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
services/web_chat_widget/
                         # Веб-виджет: FastAPI + WebSocket, схема web_widget,
                         # встроенный widget.js (Shadow DOM) и demo.html
Dockerfile.migrate       # One-shot образ миграций всех схем (контейнер db_upgrade)
scripts/init_db.sh       # Идемпотентное создание роли и БД ai_runner_clients (make init-db)
tests/unit/              # Быстрые unit-тесты без внешних Postgres/RabbitMQ
tests/integration/       # Интеграционные тесты на изолированном стеке (make test-integration)
docker-compose.yml       # Профили tg / web / migrate, внешняя сеть runner_mesh, x-logging
docs/design-plan.md      # Источник истины по этапам разработки
```

## Быстрый старт

```bash
uv sync --all-packages   # единое корневое .venv (Python 3.13)
cp .env.example .env     # заполните секреты
make                     # список целей Makefile (make help)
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

### Прокси для Telegram Bot API (`TELEGRAM_PROXY_URL`)

Если из окружения нет прямого доступа к `api.telegram.org`, прокси задаётся **только** для
клиентов `aiogram`:

```dotenv
# корневой .env или services/<service>/.env (переопределение уровня 1)
TELEGRAM_PROXY_URL=socks5://user:pass@host.docker.internal:1080
```

- Поддерживаются схемы `http://`, `https://`, `socks5://` (и `socks4://`): в SDK добавлены
  `aiogram` и `aiohttp-socks`, без которых aiogram не умеет SOCKS.
- Пустое значение (`TELEGRAM_PROXY_URL=`) или строка из пробелов трактуется как «прокси нет»,
  поэтому шаблон `.env.example` можно копировать как есть.
- Прокси на хосте доступен контейнерам как `host.docker.internal`: сервисы `tg-universal-bot`
  и `web-chat-widget` объявляют `extra_hosts: host.docker.internal:host-gateway`.
  Примеры: `socks5://host.docker.internal:1080`, `http://host.docker.internal:2080`.
- Глобальные `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY` **не используются** намеренно: они
  перехватили бы и внутренний трафик (`ai-runner`, PostgreSQL, RabbitMQ через сеть `runner_mesh`),
  сломав вызовы API, миграции и RabbitMQ. Поэтому прокси применяется точечно — единая фабрика
  `ai_runner_client.create_telegram_bot()` передаёт `AiohttpSession(proxy=...)` в `Bot`.
- `TELEGRAM_PROXY_URL` наследуется обоими сервисами от `BaseClientEnvSettings`: у
  `web_chat_widget` он действует на служебный бот-мост (`OPERATOR_TG_BOT_TOKEN`) и может быть
  переопределён в `services/web_chat_widget/.env`.
- Учётные данные прокси не попадают в логи: при включённом прокси пишется `INFO` с маской
  `scheme://host:port`, а `SecretStr` маскирует значение в `repr()` настроек.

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
uv run ai-migrate <service_package> revision -m "message"   # новая ревизия
uv run ai-migrate <service_package> upgrade head            # применить миграции
make migrate-tg                                             # схема tg_bot, контур loc (.env)
make migrate-web                                            # схема web_widget, контур loc (.env)
```

### Разграничение контуров `loc` и `test`

- `make migrate-tg` и `make migrate-web` предназначены **только** для рабочего контура `loc`:
  `ai-migrate` читает `DATABASE_URL` из `.env` (переменные окружения процесса приоритетнее файла).
- Тестовый контур описывается файлом `.env.test`, который создаётся и поддерживается **вручную**:
  ни одна цель `Makefile` его не генерирует и не перезаписывает (пароль роли `clients_user`
  и прочие секреты хранятся только там). `make test-integration` зависит от `init-db-test`
  (идемпотентное создание роли и БД по `.env.test`), затем в контейнере `ai-runner-clients-test`
  прогоняет `pytest tests/integration`; миграции `tg_bot` и `web_widget` накатывает one-shot
  контейнер `db_upgrade`, а `web-chat-widget` предварительно проходит healthcheck. Рабочая схема
  контура `loc` при этом не затрагивается.

## Docker Compose

Единый `docker-compose.yml` описывает все профили, имя проекта — `${PROJECT_NAME}-${PROJECT_ENVIRONMENT}`
(например, `ai-runner-clients-loc`), логи — через `x-logging: &default-logging` (`driver: local`),
сеть `runner_mesh` подключается как внешняя (`ai-runner-${PROJECT_ENVIRONMENT}_runner_mesh`).

| Профиль | Сервисы |
| --- | --- |
| `tg` | `db_upgrade` → `tg-universal-bot` |
| `web` | `db_upgrade` → `web-chat-widget` |
| `migrate` | только `db_upgrade` |

**Контейнер `db_upgrade`** — one-shot образ `Dockerfile.migrate` (`uv sync --frozen --no-dev
--all-packages`, поэтому `ai-migrate` видит модели обоих сервисов). Он применяет
`ai-migrate tg_universal_bot upgrade head && ai-migrate web_chat_widget upgrade head`
и завершается; сервисы ждут его через `depends_on: condition: service_completed_successfully`.
Поэтому `ai-migrate` больше не вызывается из entrypoint самих сервисов: миграции выполняются
ровно один раз и одинаково для профилей `tg` и `web`.

```bash
make up-tg      # профиль tg: db_upgrade + бот
make up-web     # профиль web: db_upgrade + веб-виджет (127.0.0.1:${WEB_WIDGET_PORT:-8080})
make migrate-up # только миграции: docker compose --profile migrate run --rm db_upgrade
make down       # остановить все профили (down --remove-orphans)
```

Сервисы читают каскад `.env` → `services/<service>/.env` и публикуют JSON-логи в stdout.
Сервисный `.env` объявлен как `required: false`: без него контейнер стартует, но Pydantic
завершит процесс с понятной ошибкой об отсутствующей переменной.

## Веб-виджет чата (`web_chat_widget`)

FastAPI-приложение обслуживает встроенный в сайт виджет и диалог с агентом:

| Маршрут | Назначение |
| --- | --- |
| `GET /health` | готовность сервиса и признак `is_active` |
| `GET /widget/config` | публичные поля конфига (`widget_title`, `accent_color`, тексты, `is_active`) с проверкой `Origin` по `allowed_origins` |
| `GET /widget.js` | встраиваемый скрипт (Vanilla JS + Shadow DOM) |
| `GET /demo` | локальная демо-страница для ручной проверки |
| `WS /ws/chat?session_id=...` | история, сообщения посетителя, ответы ассистента и оператора |

```bash
cp services/web_chat_widget/.env.example services/web_chat_widget/.env  # SERVICE_CODE, DISPLAY_NAME, OPERATOR_TG_BOT_TOKEN
make up-web
# http://127.0.0.1:8080/demo
```

- `session_id` генерируется в браузере (`web:<uuid>`) и хранится в `localStorage`; история
  переписки при открытии подтягивается из `web_widget.chat_messages`, автопереподключение
  WebSocket восстанавливает диалог без перезагрузки страницы.
- Пока сессия `ACTIVE`, сообщения уходят в `ai-runner` (`POST /api/v1/agents/{agent}/run`)
  с `client_context = {"channel": "web", "service_code": ..., "page_url": ..., "full_name": ...}`.
- При эскалации (`is_escalated = True`) сообщения посетителя пересылаются оператору через
  `OperatorBridge`; ответы оператора и уведомление о возврате диалога приходят в WebSocket
  (при закрытой вкладке — из истории при следующем открытии).
- **Мосты к операторам** выбираются полем `operator_bridge`: `telegram` — супергруппа
  с Forum Topics через служебный бот `OPERATOR_TG_BOT_TOKEN` (**отдельный** токен, иначе
  `TelegramConflictError` с `tg_universal_bot`); `crm` и `none` — `NoOpBridge` с предупреждением
  в лог (чистая точка подключения будущего CRM-моста: схема БД и маршруты не меняются).
- Идемпотентность: повторный `EscalationEvent` с `escalation_id <= last_escalation_id`
  подтверждается без создания нового топика; `last_escalation_id` сохраняется и после `release`.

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
make test-integration        # init-db-test + стек профилей web/test, pytest tests/integration в контейнере
make test-integration-down   # остановить тестовый стек (down --remove-orphans)
```

- Конфигурация тестового контура двухуровневая, как и у `loc`: корневой `.env.test` содержит
  только общую инфраструктуру (`PROJECT_ENVIRONMENT=test`, сеть `ai-runner-test_runner_mesh`,
  креды ядра, `DATABASE_URL`), а идентификация и секреты сервисов — в
  `services/<service>/.env.test` (`SERVICE_CODE`, `DISPLAY_NAME`, токены ботов).
- Все эти файлы ведутся **вручную** и не перезаписываются ни одной целью `Makefile`.
  Пароль роли `clients_user` из `DATABASE_URL` синхронизирует `init-db-test`.
- `.env.test` и `**/.env.test` в `.gitignore`.
- Тесты выполняются внутри контейнера `ai-runner-clients-test` (`tests/Dockerfile`, профиль
  `test`): исходники монтируются `:ro`, зависимости и `pytest` ставятся в образе. Запуск идёт
  после `db_upgrade` (`service_completed_successfully`) и `web-chat-widget` (`service_healthy`),
  а стек проекта гасится при любом выходе, включая падение тестов.


## Наблюдаемость

`ai_runner_client.logging.configure_logging()` пишет JSON-логи в stdout (`APP_LOG_FORMAT=json`)
с полями `level`, `service_code` и контекстом `session_id`, `agent`, `escalation_id`,
`correlation_id` — формат совместим с `loki.process "json"` в Alloy ядра.
