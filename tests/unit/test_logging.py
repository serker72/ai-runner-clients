"""Тесты JSON-логирования, совместимого с Alloy -> Loki."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from typing import Any

import pytest

from ai_runner_client.logging import configure_logging

LOGGER_NAME = "tests.logging"


def _last_payload(captured: str) -> dict[str, Any]:
    lines = [line for line in captured.splitlines() if line.strip()]
    assert lines, "no log lines were written"
    return json.loads(lines[-1])


@pytest.fixture(autouse=True)
def _reset_logging() -> Iterator[None]:
    yield
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
    root.setLevel(logging.WARNING)


def test_json_formatter_emits_alloy_compatible_fields(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging(level="DEBUG", log_format="json", service_code="svc_demo")
    logging.getLogger(LOGGER_NAME).info(
        "escalation created",
        extra={
            "session_id": "s-1",
            "agent": "Dental Support",
            "escalation_id": 7,
            "correlation_id": "c-9",
        },
    )

    payload = _last_payload(capsys.readouterr().out)

    assert payload["level"] == "INFO"
    assert payload["message"] == "escalation created"
    assert payload["service_code"] == "svc_demo"
    assert payload["logger"] == LOGGER_NAME
    assert payload["session_id"] == "s-1"
    assert payload["agent"] == "Dental Support"
    assert payload["escalation_id"] == 7
    assert payload["correlation_id"] == "c-9"
    assert payload["timestamp"].endswith("+00:00")


def test_json_formatter_serializes_exceptions(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging(level="INFO", log_format="json")
    try:
        raise RuntimeError("boom")
    except RuntimeError:
        logging.getLogger(LOGGER_NAME).exception("handler failed", extra={"correlation_id": "c-1"})

    payload = _last_payload(capsys.readouterr().out)

    assert payload["level"] == "ERROR"
    assert "RuntimeError: boom" in payload["exc_info"]
    assert payload["correlation_id"] == "c-1"
    assert "service_code" not in payload


def test_text_format_is_human_readable(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging(level="WARNING", log_format="text", service_code="svc_demo")
    logging.getLogger(LOGGER_NAME).warning("maintenance mode")

    captured = capsys.readouterr().out

    assert "WARNING" in captured
    assert "maintenance mode" in captured
    assert "svc_demo" in captured


def test_log_level_is_applied(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging(level="ERROR", log_format="json")
    logging.getLogger(LOGGER_NAME).info("should be filtered")

    assert capsys.readouterr().out == ""
