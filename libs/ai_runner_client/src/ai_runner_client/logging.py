"""Структурированное логирование, совместимое с Alloy -> Loki ядра ``ai-runner``."""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any, Literal

# Контекстные поля, которые сервисы передают через ``extra``.
CONTEXT_FIELDS: tuple[str, ...] = (
    "service_code",
    "session_id",
    "agent",
    "escalation_id",
    "correlation_id",
)

# Служебные атрибуты LogRecord, которые не являются пользовательским контекстом.
_RESERVED_ATTRS: frozenset[str] = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "message",
        "module",
        "msecs",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "taskName",
        "thread",
        "threadName",
    }
)


def _default_serializer(value: Any) -> str:
    return str(value)


class JsonFormatter(logging.Formatter):
    """Однострочный JSON-форматтер для stdout (парсится ``loki.process "json"``)."""

    def __init__(self, service_code: str | None = None) -> None:
        super().__init__()
        self.service_code = service_code

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if self.service_code:
            payload["service_code"] = self.service_code
        for key, value in record.__dict__.items():
            if key in _RESERVED_ATTRS or key.startswith("_"):
                continue
            payload[key] = value
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        if record.stack_info:
            payload["stack_info"] = record.stack_info
        # default=str не даст упасть на datetime/SecretStr (SecretStr маскирует значение в str).
        return json.dumps(payload, ensure_ascii=False, default=_default_serializer)


def configure_logging(
    level: str = "INFO",
    log_format: Literal["json", "text"] = "json",
    service_code: str | None = None,
) -> None:
    """Настраивает корневой логгер сервиса.

    Args:
        level: Уровень логирования (``LOG_LEVEL``).
        log_format: ``json`` для Alloy/Loki либо ``text`` для локальной отладки.
        service_code: Код сервиса, добавляемый в каждую JSON-запись.
    """
    handler = logging.StreamHandler(stream=sys.stdout)
    if log_format == "json":
        handler.setFormatter(JsonFormatter(service_code=service_code))
    else:
        prefix = f"%(asctime)s {service_code} " if service_code else "%(asctime)s "
        handler.setFormatter(logging.Formatter(f"{prefix}%(levelname)s [%(name)s] %(message)s"))

    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(logging.getLevelNamesMapping().get(str(level).upper(), logging.INFO))
