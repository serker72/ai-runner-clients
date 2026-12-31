"""Менеджер сценариев агентов: кэш в памяти, ETag-обновление и hot-reload."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable

import httpx
from pydantic import ValidationError

from ai_runner_client.http_client import AiRunnerClient
from ai_runner_client.scenarios import (
    AgentScenarioDefinition,
    AgentScenarioUpdatedEvent,
    CachedAgentScenario,
)

logger = logging.getLogger(__name__)

ScenarioUpdatedCallback = Callable[[CachedAgentScenario], Awaitable[None]]


class DynamicScenarioManager:
    """Хранит валидные сценарии агентов в RAM и синхронизирует их с ``ai-runner``.

    Хендлеры читают сценарий синхронно через :meth:`get` без сетевых запросов.
    При невалидном ответе API или сетевой ошибке сохраняется предыдущая
    валидная версия сценария.
    """

    def __init__(
        self,
        *,
        client: AiRunnerClient,
        on_updated: ScenarioUpdatedCallback | None = None,
    ) -> None:
        self._client = client
        self._on_updated = on_updated
        self._tracked_agent_ids: set[int] = set()
        self._scenarios: dict[int, CachedAgentScenario] = {}
        self._locks: dict[int, asyncio.Lock] = {}

    def get(self, agent_id: int) -> CachedAgentScenario | None:
        """Возвращает закэшированный сценарий синхронно, без I/O."""
        return self._scenarios.get(agent_id)

    @property
    def tracked_agent_ids(self) -> frozenset[int]:
        """Текущий набор агентов, обслуживаемых сервисом."""
        return frozenset(self._tracked_agent_ids)

    def _lock_for(self, agent_id: int) -> asyncio.Lock:
        lock = self._locks.get(agent_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[agent_id] = lock
        return lock

    async def refresh_agent(self, agent_id: int) -> CachedAgentScenario | None:
        """Обновляет сценарий одного агента с учётом текущего ``etag``."""
        async with self._lock_for(agent_id):
            return await self._refresh_agent_locked(agent_id)

    async def _refresh_agent_locked(self, agent_id: int) -> CachedAgentScenario | None:
        cached = self._scenarios.get(agent_id)
        etag = cached.content_hash if cached is not None else None
        try:
            result = await self._client.get_agent_scenario(agent_id, etag=etag)
        except (httpx.HTTPError, OSError, ValidationError):
            logger.exception(
                "scenario refresh failed, keeping previous valid version",
                extra={"agent_id": agent_id},
            )
            return cached

        if result.status == "not_modified":
            return cached

        if result.status == "not_found":
            self._scenarios.pop(agent_id, None)
            logger.info("scenario removed or absent", extra={"agent_id": agent_id})
            return None

        data = result.data
        if data is None:  # pragma: no cover - защита от неконсистентного результата
            logger.warning("scenario response without data", extra={"agent_id": agent_id})
            return cached
        try:
            definition = AgentScenarioDefinition.model_validate(data.scenario)
        except ValidationError:
            logger.exception(
                "invalid scenario received, keeping previous valid version",
                extra={"agent_id": agent_id, "schema_version": data.schema_version},
            )
            return cached

        entry = CachedAgentScenario(
            agent_id=data.agent_id,
            schema_version=data.schema_version,
            content_hash=data.content_hash,
            updated_at=data.updated_at,
            scenario=definition,
        )
        self._scenarios[agent_id] = entry
        logger.info(
            "scenario reloaded",
            extra={
                "agent_id": data.agent_id,
                "schema_version": data.schema_version,
                "content_hash": data.content_hash,
            },
        )
        await self._notify_updated(entry)
        return entry

    async def sync_agents(self, agent_ids: Iterable[int]) -> None:
        """Синхронизирует набор обслуживаемых агентов и их сценарии."""
        tracked = set(agent_ids)
        self._tracked_agent_ids = tracked
        for stale_id in list(self._scenarios):
            if stale_id not in tracked:
                self._scenarios.pop(stale_id, None)
        for agent_id in sorted(tracked):
            await self.refresh_agent(agent_id)

    async def handle_event(self, event: AgentScenarioUpdatedEvent) -> None:
        """Обрабатывает событие ``agent.scenario_updated`` из RabbitMQ."""
        if event.agent_id not in self._tracked_agent_ids:
            logger.debug(
                "scenario event for untracked agent ignored",
                extra={"agent_id": event.agent_id},
            )
            return

        async with self._lock_for(event.agent_id):
            if not event.is_active:
                self._scenarios.pop(event.agent_id, None)
                logger.info("scenario deactivated, removed from cache", extra={"agent_id": event.agent_id})
                return
            cached = self._scenarios.get(event.agent_id)
            if event.content_hash is not None and cached is not None and cached.content_hash == event.content_hash:
                logger.debug(
                    "scenario event content_hash unchanged, skipping",
                    extra={"agent_id": event.agent_id},
                )
                return
            await self._refresh_agent_locked(event.agent_id)

    async def _notify_updated(self, entry: CachedAgentScenario) -> None:
        if self._on_updated is None:
            return
        try:
            await self._on_updated(entry)
        except Exception:
            logger.exception("scenario update hook failed", extra={"agent_id": entry.agent_id})
