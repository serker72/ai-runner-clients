"""Smoke-проверка веб-виджета, поднятого сервисом ``web-chat-widget`` тестового стека.

Контейнер ``ai-runner-clients-test`` стартует только после ``service_healthy``
виджета (см. ``depends_on`` в ``docker-compose.yml``), поэтому ``/health``
обязан отвечать сразу. Адрес передаётся переменной ``WEB_WIDGET_BASE_URL``.
"""

from __future__ import annotations

import os

import httpx
import pytest

WEB_WIDGET_BASE_URL = os.getenv("WEB_WIDGET_BASE_URL")

pytestmark = pytest.mark.skipif(
    WEB_WIDGET_BASE_URL is None,
    reason="WEB_WIDGET_BASE_URL is not set",
)


async def test_web_widget_health_reports_ok() -> None:
    assert WEB_WIDGET_BASE_URL is not None
    async with httpx.AsyncClient(base_url=WEB_WIDGET_BASE_URL, timeout=10.0) as client:
        response = await client.get("/health")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ok"
    assert payload["service_code"]
