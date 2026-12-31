"""Unit-тесты канало-независимого движка ``ScenarioEngine`` (SDK)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from ai_runner_client.scenario_engine import (
    MAX_CHAIN_HOPS,
    AskInputStep,
    EscalateAction,
    InputErrorStep,
    ScenarioEngine,
    ScenarioState,
    ShowMenuStep,
    ShowMessageStep,
    StartAiChatAction,
    format_escalation_summary,
    substitute_variables,
)
from ai_runner_client.scenarios import AgentScenarioDefinition, CachedAgentScenario

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def make_cached(definition: dict[str, Any], *, agent_id: int = 1, content_hash: str = "hash-1") -> CachedAgentScenario:
    return CachedAgentScenario(
        agent_id=agent_id,
        schema_version=1,
        content_hash=content_hash,
        updated_at=NOW,
        scenario=AgentScenarioDefinition.model_validate(definition),
    )


def test_format_escalation_summary_formats_variables_and_handles_empty() -> None:
    action = EscalateAction(
        reason="Нужна помощь",
        urgency="high",
        variables={"client_phone": "+79991234567", "client_name": "Иван"},
    )

    summary = format_escalation_summary(action)

    assert "client_phone: +79991234567" in summary
    assert "client_name: Иван" in summary
    assert "оператор" not in summary.lower()
    assert format_escalation_summary(EscalateAction(reason="Нужна помощь")) == ""


def menu_scenario() -> dict[str, Any]:
    return {
        "version": 1,
        "entry": "root",
        "nodes": {
            "root": {
                "type": "menu",
                "text": "Выберите действие",
                "buttons": [
                    {"id": "book", "text": "Записаться", "next": "ask_phone"},
                    {"id": "ask", "text": "Задать вопрос", "action": "start_ai_chat"},
                    {"id": "site", "text": "Сайт", "action": "open_url", "url": "https://example.com"},
                ],
            },
            "ask_phone": {
                "type": "input",
                "text": "Введите телефон",
                "input_type": "phone",
                "save_as": "client_phone",
                "next": "confirm",
            },
            "confirm": {
                "type": "message",
                "text": "Спасибо, {client_phone}!",
                "action": "escalate",
                "reason": "Клиент {client_phone} просит записаться",
                "urgency": "high",
            },
        },
    }


class TestStart:
    def test_start_menu(self) -> None:
        engine = ScenarioEngine()
        result = engine.start(make_cached(menu_scenario()), channel="telegram")
        assert result.state is not None
        assert result.state.current_node_id == "root"
        assert result.state.step_seq == 1
        assert result.terminal_action is None
        assert len(result.steps) == 1
        step = result.steps[0]
        assert isinstance(step, ShowMenuStep)
        assert step.node_id == "root"
        assert step.step_seq == 1
        assert [button.id for button in step.buttons] == ["book", "ask", "site"]
        assert step.buttons[2].kind == "open_url"
        assert step.buttons[2].url == "https://example.com/"

    def test_start_input(self) -> None:
        definition = {
            "version": 1,
            "entry": "phone",
            "nodes": {
                "phone": {
                    "type": "input",
                    "text": "Телефон?",
                    "input_type": "phone",
                    "save_as": "client_phone",
                    "next": "done",
                    "cancel_next": "done",
                },
                "done": {"type": "message", "text": "Готово", "action": "start_ai_chat"},
            },
        }
        result = ScenarioEngine().start(make_cached(definition), channel="web")
        assert result.state is not None
        assert result.state.current_node_id == "phone"
        step = result.steps[0]
        assert isinstance(step, AskInputStep)
        assert step.input_type == "phone"
        assert step.required is True
        assert step.can_cancel is True

    def test_message_chain_message_message_menu(self) -> None:
        definition = {
            "version": 1,
            "entry": "m1",
            "nodes": {
                "m1": {"type": "message", "text": "Первое", "next": "m2"},
                "m2": {"type": "message", "text": "Второе", "next": "menu"},
                "menu": {
                    "type": "menu",
                    "text": "Меню",
                    "buttons": [{"id": "a", "text": "A", "next": "m1"}],
                },
            },
        }
        result = ScenarioEngine().start(make_cached(definition), channel="telegram")
        assert result.state is not None
        assert result.state.current_node_id == "menu"
        assert [type(step).__name__ for step in result.steps] == [
            "ShowMessageStep",
            "ShowMessageStep",
            "ShowMenuStep",
        ]
        assert isinstance(result.steps[0], ShowMessageStep)
        assert result.steps[0].text == "Первое"

    def test_message_chain_cycle_guard(self) -> None:
        definition = {
            "version": 1,
            "entry": "a",
            "nodes": {
                "a": {"type": "message", "text": "A", "next": "b"},
                "b": {"type": "message", "text": "B", "next": "a"},
            },
        }
        result = ScenarioEngine().start(make_cached(definition), channel="telegram")
        assert result.state is None
        assert isinstance(result.terminal_action, StartAiChatAction)
        assert len(result.steps) == MAX_CHAIN_HOPS

    def test_message_none_without_next_falls_back_to_ai_chat(self) -> None:
        definition = {
            "version": 1,
            "entry": "m",
            "nodes": {"m": {"type": "message", "text": "Тупик", "action": "none"}},
        }
        result = ScenarioEngine().start(make_cached(definition), channel="telegram")
        assert result.state is None
        assert isinstance(result.terminal_action, StartAiChatAction)
        assert len(result.steps) == 1

    def test_message_start_ai_chat_action(self) -> None:
        definition = {
            "version": 1,
            "entry": "m",
            "nodes": {"m": {"type": "message", "text": "Перехожу в чат", "action": "start_ai_chat"}},
        }
        result = ScenarioEngine().start(make_cached(definition), channel="telegram")
        assert result.state is None
        assert isinstance(result.terminal_action, StartAiChatAction)


class TestChannelFiltering:
    def scenario(self) -> dict[str, Any]:
        return {
            "version": 1,
            "entry": "root",
            "nodes": {
                "root": {
                    "type": "menu",
                    "text": "Меню",
                    "buttons": [
                        {"id": "both", "text": "Обе", "next": "root"},
                        {"id": "tg_only", "text": "ТГ", "next": "root", "only_channels": ["telegram"]},
                        {"id": "web_only", "text": "Веб", "next": "root", "only_channels": ["web"]},
                        {"id": "no_web", "text": "Без веба", "next": "root", "exclude_channels": ["web"]},
                        {"id": "no_tg", "text": "Без тг", "next": "root", "exclude_channels": ["telegram"]},
                    ],
                }
            },
        }

    def test_telegram_filtering(self) -> None:
        result = ScenarioEngine().start(make_cached(self.scenario()), channel="telegram")
        step = result.steps[0]
        assert isinstance(step, ShowMenuStep)
        assert [button.id for button in step.buttons] == ["both", "tg_only", "no_web"]

    def test_web_filtering(self) -> None:
        result = ScenarioEngine().start(make_cached(self.scenario()), channel="web")
        step = result.steps[0]
        assert isinstance(step, ShowMenuStep)
        assert [button.id for button in step.buttons] == ["both", "web_only", "no_tg"]

    def test_all_buttons_filtered_out(self) -> None:
        definition = {
            "version": 1,
            "entry": "root",
            "nodes": {
                "root": {
                    "type": "menu",
                    "text": "Меню",
                    "buttons": [
                        {"id": "tg_only", "text": "ТГ", "next": "root", "only_channels": ["telegram"]},
                    ],
                }
            },
        }
        result = ScenarioEngine().start(make_cached(definition), channel="web")
        assert result.state is None
        assert isinstance(result.terminal_action, StartAiChatAction)


class TestFlowAndVariables:
    def test_menu_input_message_escalate_with_substitution(self) -> None:
        engine = ScenarioEngine()
        cached = make_cached(menu_scenario())
        started = engine.start(cached, channel="telegram")
        assert started.state is not None

        clicked = engine.on_button_click(cached, started.state, "book", channel="telegram")
        assert clicked.state is not None
        input_step = clicked.steps[0]
        assert isinstance(input_step, AskInputStep)

        entered = engine.on_input(cached, clicked.state, "8 (999) 123-45-67", channel="telegram")
        assert entered.state is None
        assert isinstance(entered.terminal_action, EscalateAction)
        assert entered.terminal_action.urgency == "high"
        assert entered.terminal_action.reason == "Клиент +79991234567 просит записаться"
        assert entered.terminal_action.variables == {"client_phone": "+79991234567"}
        message = entered.steps[0]
        assert isinstance(message, ShowMessageStep)
        assert message.text == "Спасибо, +79991234567!"

    def test_unknown_placeholder_and_attribute_injection_safe(self) -> None:
        variables = {"name": "Иван"}
        assert substitute_variables("Привет, {name}!", variables) == "Привет, Иван!"
        assert substitute_variables("Привет, {missing}!", variables) == "Привет, {missing}!"
        assert substitute_variables("{0.__class__}", variables) == "{0.__class__}"
        assert substitute_variables("{name.__class__}", variables) == "{name.__class__}"

    def test_menu_button_escalate(self) -> None:
        definition = {
            "version": 1,
            "entry": "root",
            "nodes": {
                "root": {
                    "type": "menu",
                    "text": "Меню",
                    "buttons": [
                        {
                            "id": "op",
                            "text": "Оператор",
                            "action": "escalate",
                            "urgency": "critical",
                            "reason": "Нужен оператор",
                        }
                    ],
                }
            },
        }
        engine = ScenarioEngine()
        cached = make_cached(definition)
        started = engine.start(cached, channel="web")
        assert started.state is not None
        clicked = engine.on_button_click(cached, started.state, "op", channel="web")
        assert clicked.state is None
        assert isinstance(clicked.terminal_action, EscalateAction)
        assert clicked.terminal_action.urgency == "critical"
        assert clicked.terminal_action.reason == "Нужен оператор"

    def test_menu_start_ai_chat_button(self) -> None:
        engine = ScenarioEngine()
        cached = make_cached(menu_scenario())
        started = engine.start(cached, channel="telegram")
        assert started.state is not None
        clicked = engine.on_button_click(cached, started.state, "ask", channel="telegram")
        assert clicked.state is None
        assert isinstance(clicked.terminal_action, StartAiChatAction)

    def test_unknown_button_keeps_state(self) -> None:
        engine = ScenarioEngine()
        cached = make_cached(menu_scenario())
        started = engine.start(cached, channel="telegram")
        assert started.state is not None
        clicked = engine.on_button_click(cached, started.state, "nope", channel="telegram")
        assert clicked.state is not None
        assert clicked.steps == []


class TestInputValidation:
    def build(self, input_type: str, **overrides: Any) -> dict[str, Any]:
        node: dict[str, Any] = {
            "type": "input",
            "text": "Введите",
            "input_type": input_type,
            "save_as": "value",
            "next": "done",
        }
        node.update(overrides)
        return {
            "version": 1,
            "entry": "ask",
            "nodes": {
                "ask": node,
                "done": {"type": "message", "text": "OK {value}", "action": "start_ai_chat"},
                "cancel": {"type": "message", "text": "Отменено", "action": "start_ai_chat"},
            },
        }

    def run_input(self, definition: dict[str, Any], value: str) -> tuple[Any, Any]:
        engine = ScenarioEngine()
        cached = make_cached(definition)
        started = engine.start(cached, channel="telegram")
        assert started.state is not None
        return engine.on_input(cached, started.state, value, channel="telegram"), cached

    def test_text_required_empty(self) -> None:
        result, _ = self.run_input(self.build("text"), "   ")
        assert result.state is not None
        assert isinstance(result.steps[0], InputErrorStep)
        assert result.steps[0].text == "Пожалуйста, введите текст."

    def test_text_optional_empty_passes(self) -> None:
        result, _ = self.run_input(self.build("text", required=False), "   ")
        assert result.state is None
        assert isinstance(result.terminal_action, StartAiChatAction)
        assert result.terminal_action.variables == {}

    def test_phone_variants(self) -> None:
        result, _ = self.run_input(self.build("phone"), "+7 (999) 123-45-67")
        assert result.terminal_action.variables == {"value": "+79991234567"}
        result, _ = self.run_input(self.build("phone"), "89991234567")
        assert result.terminal_action.variables == {"value": "+79991234567"}
        result, _ = self.run_input(self.build("phone"), "12345")
        assert isinstance(result.steps[0], InputErrorStep)
        assert result.steps[0].text == "Введите корректный номер телефона."

    def test_email(self) -> None:
        result, _ = self.run_input(self.build("email"), "user@example.com")
        assert result.terminal_action.variables == {"value": "user@example.com"}
        result, _ = self.run_input(self.build("email"), "not-an-email")
        assert isinstance(result.steps[0], InputErrorStep)

    def test_date(self) -> None:
        result, _ = self.run_input(self.build("date"), "31.12.2026")
        assert result.terminal_action.variables == {"value": "2026-12-31"}
        result, _ = self.run_input(self.build("date"), "2026-12-31")
        assert result.terminal_action.variables == {"value": "2026-12-31"}
        result, _ = self.run_input(self.build("date"), "32.13.2026")
        assert isinstance(result.steps[0], InputErrorStep)

    def test_number(self) -> None:
        result, _ = self.run_input(self.build("number"), "12,5")
        assert result.terminal_action.variables == {"value": "12.5"}
        result, _ = self.run_input(self.build("number"), "abc")
        assert isinstance(result.steps[0], InputErrorStep)

    def test_custom_error_text(self) -> None:
        result, _ = self.run_input(self.build("text", error_text="Своя ошибка"), "")
        assert result.steps[0].text == "Своя ошибка"

    def test_validation_regex_fullmatch(self) -> None:
        definition = self.build("text", validation_regex=r"\d{4}")
        result, _ = self.run_input(definition, "1234")
        assert result.terminal_action.variables == {"value": "1234"}
        result, _ = self.run_input(definition, "12345")
        assert isinstance(result.steps[0], InputErrorStep)

    def test_cancel_with_cancel_next(self) -> None:
        engine = ScenarioEngine()
        cached = make_cached(self.build("text", cancel_next="cancel"))
        started = engine.start(cached, channel="telegram")
        assert started.state is not None
        cancelled = engine.on_cancel(cached, started.state, channel="telegram")
        assert cancelled.state is None
        assert isinstance(cancelled.steps[0], ShowMessageStep)
        assert cancelled.steps[0].text == "Отменено"

    def test_cancel_without_cancel_next_ignored(self) -> None:
        engine = ScenarioEngine()
        cached = make_cached(self.build("text"))
        started = engine.start(cached, channel="telegram")
        assert started.state is not None
        cancelled = engine.on_cancel(cached, started.state, channel="telegram")
        assert cancelled.state is not None
        assert cancelled.state.current_node_id == "ask"
        assert cancelled.steps == []

    def test_input_error_keeps_node_and_step_seq(self) -> None:
        engine = ScenarioEngine()
        cached = make_cached(self.build("text"))
        started = engine.start(cached, channel="telegram")
        assert started.state is not None
        result = engine.on_input(cached, started.state, "", channel="telegram")
        assert result.state is not None
        assert result.state.current_node_id == "ask"
        assert result.state.step_seq == started.state.step_seq


class TestBuiltinFlowFallback:
    def build(self, fallback: str) -> dict[str, Any]:
        return {
            "version": 1,
            "entry": "flow",
            "nodes": {
                "flow": {
                    "type": "builtin_flow",
                    "flow": "yclients_booking",
                    "on_complete": "done",
                    "on_cancel": "cancel",
                    "unsupported_fallback": fallback,
                },
                "done": {"type": "message", "text": "Готово", "action": "start_ai_chat"},
                "cancel": {"type": "message", "text": "Отмена", "action": "start_ai_chat"},
            },
        }

    def test_fallback_start_ai_chat(self) -> None:
        result = ScenarioEngine().start(make_cached(self.build("start_ai_chat")), channel="telegram")
        assert result.state is None
        assert isinstance(result.terminal_action, StartAiChatAction)

    def test_fallback_escalate(self) -> None:
        result = ScenarioEngine().start(make_cached(self.build("escalate")), channel="web")
        assert result.state is None
        assert isinstance(result.terminal_action, EscalateAction)

    def test_fallback_skip(self) -> None:
        result = ScenarioEngine().start(make_cached(self.build("skip")), channel="telegram")
        assert result.state is None
        assert isinstance(result.terminal_action, StartAiChatAction)
        assert isinstance(result.steps[0], ShowMessageStep)
        assert result.steps[0].text == "Отмена"


class TestHotReload:
    def test_missing_current_node_restarts_from_entry(self) -> None:
        engine = ScenarioEngine()
        old = make_cached(menu_scenario(), content_hash="old")
        started = engine.start(old, channel="telegram")
        assert started.state is not None
        clicked = engine.on_button_click(old, started.state, "book", channel="telegram")
        assert clicked.state is not None
        assert clicked.state.current_node_id == "ask_phone"

        updated_definition = {
            "version": 1,
            "entry": "new_root",
            "nodes": {
                "new_root": {
                    "type": "menu",
                    "text": "Новое меню",
                    "buttons": [{"id": "x", "text": "X", "action": "start_ai_chat"}],
                }
            },
        }
        updated = make_cached(updated_definition, content_hash="new")
        result = engine.on_input(updated, clicked.state, "+79991234567", channel="telegram")
        assert result.state is not None
        assert result.state.current_node_id == "new_root"
        assert result.state.scenario_hash == "new"
        step = result.steps[0]
        assert isinstance(step, ShowMenuStep)
        assert step.text == "Новое меню"

    def test_state_roundtrip_json(self) -> None:
        state = ScenarioState(
            agent_id=7,
            scenario_hash="h",
            current_node_id="root",
            variables={"a": "b"},
            step_seq=3,
        )
        restored = ScenarioState.model_validate_json(state.model_dump_json())
        assert restored == state
