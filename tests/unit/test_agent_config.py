"""Unit-тесты устойчивой привязки к агенту по ``agent_id`` (Expand-фаза).

Покрытие:
  * валидация старого (только ``agent_name``) и нового (``agent_id`` / ``default_agent_id``)
    конфигов обоих сервисов;
  * резолв агента: приоритет ``agent_id``, fallback по ``agent_name``;
  * формат ``session_id`` ``tg:<service>:<user>:<agent_id>`` и fallback на slug;
  * устойчивость ``session_id`` при переименовании агента в ``ai-runner``.
"""

from __future__ import annotations

from typing import Any

from tg_universal_bot.bot_config import (
    AgentOption,
    TelegramBotConfig,
    resolve_agent_id,
    resolve_agent_name_by_id,
)
from tg_universal_bot.repository import build_session_id
from web_chat_widget.widget_config import WebWidgetConfig

SERVICE_CODE = "tg_test_bot"
USER_ID = 42
AGENT_NAME = "Dental Support"
RENAMED_AGENT_NAME = "Dental Support 2.0"
AGENT_ID = 101


# --- Валидация конфигов ----------------------------------------------------


def test_tg_config_accepts_legacy_config_without_agent_id() -> None:
    config = TelegramBotConfig.model_validate(
        {
            "mode": "multi",
            "default_agent": AGENT_NAME,
            "available_agents": [{"agent_name": AGENT_NAME, "title": "Стоматология"}],
        }
    )

    assert config.default_agent_id is None
    assert config.available_agents[0].agent_id is None
    assert resolve_agent_id(config, AGENT_NAME) is None


def test_tg_config_accepts_config_with_agent_id() -> None:
    config = TelegramBotConfig.model_validate(
        {
            "mode": "multi",
            "default_agent": AGENT_NAME,
            "default_agent_id": AGENT_ID,
            "available_agents": [
                {"agent_name": AGENT_NAME, "agent_id": AGENT_ID, "title": "Стоматология"},
                {"agent_name": "Operator", "agent_id": 202, "title": "Оператор"},
            ],
        }
    )

    assert config.default_agent_id == AGENT_ID
    assert [option.agent_id for option in config.available_agents] == [AGENT_ID, 202]
    assert resolve_agent_id(config, "Operator") == 202


def test_web_widget_config_accepts_legacy_config_without_agent_id() -> None:
    config = WebWidgetConfig.model_validate({"default_agent": AGENT_NAME})

    assert config.default_agent_id is None


def test_web_widget_config_accepts_default_agent_id() -> None:
    config = WebWidgetConfig.model_validate({"default_agent": AGENT_NAME, "default_agent_id": AGENT_ID})

    assert config.default_agent_id == AGENT_ID


# --- Резолв агента --------------------------------------------------------


def test_resolve_agent_id_prefers_available_agents_then_default() -> None:
    config = TelegramBotConfig(
        default_agent=AGENT_NAME,
        default_agent_id=AGENT_ID,
        available_agents=[
            AgentOption(agent_name=AGENT_NAME, title="Стоматология"),
            AgentOption(agent_name="Operator", agent_id=202, title="Оператор"),
        ],
    )

    # Явный agent_id пункта меню приоритетнее default_agent_id.
    assert resolve_agent_id(config, "Operator") == 202
    # Агент без agent_id, совпадающий с default_agent, берёт default_agent_id.
    assert resolve_agent_id(config, AGENT_NAME) == AGENT_ID
    # Агент, которого нет в конфиге, остаётся привязанным только по имени.
    assert resolve_agent_id(config, "Unknown Agent") is None


def test_resolve_agent_name_by_id_returns_current_name_after_rename() -> None:
    config = TelegramBotConfig(
        default_agent=RENAMED_AGENT_NAME,
        default_agent_id=AGENT_ID,
        available_agents=[AgentOption(agent_name="Operator", agent_id=202, title="Оператор")],
    )

    assert resolve_agent_name_by_id(config, AGENT_ID) == RENAMED_AGENT_NAME
    assert resolve_agent_name_by_id(config, 999) is None


# --- session_id -----------------------------------------------------------


def test_build_session_id_prefers_agent_id_and_falls_back_to_slug() -> None:
    assert build_session_id(SERVICE_CODE, USER_ID, AGENT_NAME, AGENT_ID) == f"tg:{SERVICE_CODE}:{USER_ID}:{AGENT_ID}"
    assert build_session_id(SERVICE_CODE, USER_ID, AGENT_NAME) == f"tg:{SERVICE_CODE}:{USER_ID}:dental-support"


def test_session_id_is_stable_when_agent_renamed() -> None:
    """``session_id`` строится из ``agent_id``, поэтому переименование его не меняет."""
    before = build_session_id(SERVICE_CODE, USER_ID, AGENT_NAME, AGENT_ID)
    after = build_session_id(SERVICE_CODE, USER_ID, RENAMED_AGENT_NAME, AGENT_ID)

    assert before == after == f"tg:{SERVICE_CODE}:{USER_ID}:{AGENT_ID}"


def test_available_agents_accept_agent_id_in_dict_payload() -> None:
    payload: dict[str, Any] = {
        "mode": "multi",
        "available_agents": [
            {"agent_name": AGENT_NAME, "agent_id": AGENT_ID, "title": "Стоматология", "description": "  "},
        ],
    }

    config = TelegramBotConfig.model_validate(payload)

    assert config.available_agents[0].model_dump() == {
        "agent_name": AGENT_NAME,
        "agent_id": AGENT_ID,
        "title": "Стоматология",
        "description": "  ",
    }
