"""Асинхронный HTTP-клиент публичного API ``ai-runner``."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Final, cast

import httpx
from pydantic import BaseModel, SecretStr

from ai_runner_client.scenarios import AgentScenarioResponse, ScenarioFetchResult
from ai_runner_client.schemas import (
    ClientConfigResponse,
    EscalateSessionRequest,
    EscalateSessionResponse,
    EscalationUrgency,
    RunRequest,
    RunResponse,
    SessionMessageResponse,
    SessionMessageRole,
    SessionStatusResponse,
)
from ai_runner_client.settings import secret_value

logger = logging.getLogger(__name__)

RETRYABLE_STATUS_CODES: Final[frozenset[int]] = frozenset({502, 503, 504})
API_PREFIX: Final[str] = "/api/v1"


class AiRunnerClient:
    """Тонкая обёртка над ``httpx.AsyncClient`` с заголовком ``X-API-Key`` и ретраями."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: SecretStr | str,
        timeout: float = 30.0,
        max_retries: int = 3,
        backoff_factor: float = 0.5,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._max_retries = max(0, max_retries)
        self._backoff_factor = max(0.0, backoff_factor)
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            headers={"X-API-Key": secret_value(api_key)},
            timeout=timeout,
            transport=transport,
        )

    async def __aenter__(self) -> AiRunnerClient:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def register_client(
        self,
        service_code: str,
        display_name: str,
        config_model: type[BaseModel],
    ) -> ClientConfigResponse:
        """Саморегистрация клиента с JSON Schema и значениями конфига по умолчанию."""
        payload: dict[str, Any] = {
            "service_code": service_code,
            "display_name": display_name,
            "config_schema": config_model.model_json_schema(),
            "default_config": config_model().model_dump(mode="json"),
        }
        response = await self._request("POST", f"{API_PREFIX}/clients/register", json_body=payload)
        return ClientConfigResponse.model_validate(response.json())

    async def get_client_config(self, service_code: str) -> ClientConfigResponse:
        """Читает актуальный конфиг клиента."""
        response = await self._request("GET", f"{API_PREFIX}/clients/{service_code}/config")
        return ClientConfigResponse.model_validate(response.json())

    async def run_agent(
        self,
        agent_id: int,
        prompt: str,
        session_id: str,
        client_context: dict[str, Any] | None = None,
    ) -> RunResponse:
        """Запускает агента в рамках сессии.

        Идентификатор агента передаётся только в маршруте: привязка по имени
        агента не поддерживается, чтобы переименование агента в ``ai-runner``
        не рвало связь с существующими сессиями.
        """
        payload = RunRequest(prompt=prompt, session_id=session_id, client_context=client_context)
        response = await self._request(
            "POST",
            f"{API_PREFIX}/agents/{agent_id}/run",
            json_body=payload.model_dump(mode="json"),
        )
        return RunResponse.model_validate(response.json())

    async def get_agent_scenario(
        self,
        agent_id: int,
        *,
        etag: str | None = None,
    ) -> ScenarioFetchResult:
        """Получает сценарий агента с условным запросом ``If-None-Match``.

        Штатные ответы ``200``, ``304`` и ``404`` не считаются ошибками и не
        ретраятся; сетевые ошибки и ``5xx`` обрабатываются штатным механизмом
        ретраев и пробрасываются наверх.
        """
        headers = {"If-None-Match": f'"{etag}"'} if etag is not None else None
        response = await self._request(
            "GET",
            f"{API_PREFIX}/agents/{agent_id}/scenario",
            headers=headers,
            allowed_statuses=frozenset({304, 404}),
        )
        if response.status_code == 304:
            return ScenarioFetchResult(status="not_modified", data=None)
        if response.status_code == 404:
            return ScenarioFetchResult(status="not_found", data=None)
        return ScenarioFetchResult(
            status="ok",
            data=AgentScenarioResponse.model_validate(response.json()),
        )

    async def release_session(self, session_id: str) -> SessionStatusResponse:
        """Возвращает сессию от оператора к ИИ."""
        response = await self._request("POST", f"{API_PREFIX}/sessions/{session_id}/release")
        return SessionStatusResponse.model_validate(response.json())

    async def escalate_session(
        self,
        session_id: str,
        *,
        agent_id: int,
        reason: str,
        urgency: str = "normal",
        summary: str = "",
    ) -> EscalateSessionResponse:
        """Создаёт эскалацию сессии на оператора.

        Штатно ядро отвечает ``201 Created``; повторный запрос для уже
        эскалированной сессии возвращает ``200 OK`` с ``already_escalated=True``.
        Оба ответа считаются успешными.
        """
        payload = EscalateSessionRequest(
            agent_id=agent_id,
            reason=reason,
            urgency=cast(EscalationUrgency, urgency),
            summary=summary,
        )
        response = await self._request(
            "POST",
            f"{API_PREFIX}/sessions/{session_id}/escalate",
            json_body=payload.model_dump(mode="json"),
        )
        return EscalateSessionResponse.model_validate(response.json())

    async def save_session_message(
        self,
        session_id: str,
        role: SessionMessageRole,
        content: str,
        correlation_id: str | None = None,
    ) -> SessionMessageResponse:
        """Дописывает реплику пользователя/оператора или служебное событие в историю сессии."""
        payload: dict[str, Any] = {
            "role": role,
            "content": content,
            "correlation_id": correlation_id,
        }
        response = await self._request(
            "POST",
            f"{API_PREFIX}/sessions/{session_id}/messages",
            json_body=payload,
        )
        return SessionMessageResponse.model_validate(response.json())

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        allowed_statuses: frozenset[int] = frozenset(),
    ) -> httpx.Response:
        last_error: httpx.HTTPError | None = None
        for attempt in range(self._max_retries + 1):
            if attempt:
                await asyncio.sleep(self._backoff_factor * (2 ** (attempt - 1)))
            try:
                response = await self._client.request(method, path, json=json_body, headers=headers)
            except httpx.TransportError as exc:
                last_error = exc
                logger.warning(
                    "ai-runner transport error, retrying",
                    extra={"correlation_id": None, "attempt": attempt + 1},
                )
                continue
            if response.status_code in RETRYABLE_STATUS_CODES and attempt < self._max_retries:
                logger.warning(
                    "ai-runner transient error, retrying",
                    extra={"attempt": attempt + 1, "status_code": response.status_code},
                )
                last_error = httpx.HTTPStatusError(
                    f"transient status {response.status_code}",
                    request=response.request,
                    response=response,
                )
                continue
            if response.status_code in allowed_statuses:
                return response
            response.raise_for_status()
            return response

        if last_error is None:  # pragma: no cover - защита от неконсистентного состояния
            raise RuntimeError(f"{method} {path} failed without a captured error")
        raise last_error
