"""Unit-тесты best-effort записи ``operator``/``system`` сообщений в историю ``ai-runner``."""

from __future__ import annotations

import logging
from typing import Any

import pytest

from ai_runner_client.session_messages import (
    ESCALATION_EVENT_TEXT,
    SessionMessageRecorder,
    escalation_correlation_id,
    release_event_text,
)


class FakeCore:
    """Фейк ``AiRunnerClient.save_session_message``."""

    def __init__(self, *, error: Exception | None = None) -> None:
        self.calls: list[tuple[str, str, str, str | None]] = []
        self.error = error

    async def save_session_message(
        self,
        session_id: str,
        role: str,
        content: str,
        correlation_id: str | None = None,
    ) -> Any:
        if self.error is not None:
            raise self.error
        self.calls.append((session_id, role, content, correlation_id))
        return object()


async def test_save_user_sends_role_user() -> None:
    core = FakeCore()
    recorder = SessionMessageRecorder(core=core, service_code="tg_test")

    saved = await recorder.save_user("tg:tg_test:42:303", "Оператор, вы здесь?", correlation_id="escalation:7")

    assert saved is True
    assert core.calls == [("tg:tg_test:42:303", "user", "Оператор, вы здесь?", "escalation:7")]


async def test_save_operator_sends_role_operator() -> None:
    core = FakeCore()
    recorder = SessionMessageRecorder(core=core, service_code="tg_test")

    saved = await recorder.save_operator("tg:tg_test:42:303", "Я на связи", correlation_id="escalation:7")

    assert saved is True
    assert core.calls == [("tg:tg_test:42:303", "operator", "Я на связи", "escalation:7")]


async def test_save_system_sends_role_system() -> None:
    core = FakeCore()
    recorder = SessionMessageRecorder(core=core)

    saved = await recorder.save_system("web:widget:1", ESCALATION_EVENT_TEXT)

    assert saved is True
    assert core.calls == [("web:widget:1", "system", ESCALATION_EVENT_TEXT, None)]


async def test_transport_error_is_swallowed_and_logged(caplog: pytest.LogCaptureFixture) -> None:
    core = FakeCore(error=RuntimeError("ai-runner недоступен"))
    recorder = SessionMessageRecorder(core=core, service_code="tg_test")

    with caplog.at_level(logging.WARNING):
        saved = await recorder.save_operator("tg:tg_test:42:303", "Я на связи", correlation_id="escalation:7")

    assert saved is False
    assert core.calls == []
    record = next(record for record in caplog.records if record.levelno == logging.WARNING)
    assert record.getMessage() == "failed to save session message"
    assert record.session_id == "tg:tg_test:42:303"  # type: ignore[attr-defined]
    assert record.role == "operator"  # type: ignore[attr-defined]
    assert record.correlation_id == "escalation:7"  # type: ignore[attr-defined]
    assert record.service_code == "tg_test"  # type: ignore[attr-defined]


async def test_blank_content_is_not_sent() -> None:
    core = FakeCore()
    recorder = SessionMessageRecorder(core=core)

    assert await recorder.save_system("s-1", "   ") is False
    assert core.calls == []


def test_release_event_text_covers_all_reasons() -> None:
    assert release_event_text("operator")
    assert release_event_text("user_cancel")
    assert release_event_text("timeout")
    assert "unknown" in release_event_text("unknown")


def test_escalation_correlation_id() -> None:
    assert escalation_correlation_id(7) == "escalation:7"
    assert escalation_correlation_id(None) is None
