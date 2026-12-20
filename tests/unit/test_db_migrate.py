"""Тесты параметризованного раннера Alembic ``ai-migrate`` без реальной БД."""

from __future__ import annotations

import importlib
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from ai_runner_client.db.base import make_include_name, make_schema_base
from ai_runner_client.db.cli import (
    TEMPLATE_DIR,
    MigrationConfigError,
    build_alembic_config,
    load_database_url,
    resolve_target,
)

MODELS_WITH_SCHEMA = """\
from sqlalchemy import String
from sqlalchemy.orm import Mapped, mapped_column

from ai_runner_client.db.base import make_schema_base

Base = make_schema_base("{schema}")


class Widget(Base):
    __tablename__ = "widgets"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64))
"""

MODELS_WITHOUT_BASE = '''\
"""Модуль без Base: ai-migrate должен выдать понятную ошибку."""
'''

DB_URL = "postgresql+psycopg://clients_user:change-me@localhost:5432/ai_runner_clients"


def _create_service_package(root: Path, package: str, schema: str) -> Path:
    package_dir = root / package
    (package_dir / "migrations").mkdir(parents=True)
    (package_dir / "__init__.py").write_text("", encoding="utf-8")
    (package_dir / "models.py").write_text(
        MODELS_WITH_SCHEMA.format(schema=schema),
        encoding="utf-8",
    )
    return package_dir


def _drop_modules(*names: str) -> None:
    for name in names:
        sys.modules.pop(f"{name}.models", None)
        sys.modules.pop(name, None)


@pytest.fixture
def demo_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    package_dir = _create_service_package(tmp_path, "demo_service", "demo_schema")
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    _drop_modules("demo_service")
    yield package_dir
    _drop_modules("demo_service")


def test_build_alembic_config_resolves_metadata_and_paths(demo_package: Path) -> None:
    cfg = build_alembic_config("demo_service", DB_URL)
    models = importlib.import_module("demo_service.models")

    assert cfg.attributes["schema"] == "demo_schema"
    assert cfg.attributes["target_metadata"] is models.Base.metadata
    assert cfg.attributes["database_url"] == DB_URL

    script_location = Path(cfg.get_main_option("script_location"))
    assert script_location == TEMPLATE_DIR
    assert (script_location / "env.py").is_file()
    assert (script_location / "script.py.mako").is_file()
    assert Path(cfg.get_main_option("version_locations")) == demo_package / "migrations"


def test_template_env_creates_schema_and_isolates_autogenerate(demo_package: Path) -> None:
    env_source = (TEMPLATE_DIR / "env.py").read_text(encoding="utf-8")

    assert 'CREATE SCHEMA IF NOT EXISTS "{schema}"' in env_source
    assert "version_table_schema=schema" in env_source
    assert "include_name=include_name" in env_source


def test_resolve_target_reports_schema_name(demo_package: Path) -> None:
    metadata, schema, versions_dir = resolve_target("demo_service")

    assert schema == "demo_schema"
    assert metadata.schema == "demo_schema"
    assert metadata.naming_convention["pk"] == "pk_%(table_name)s"
    assert versions_dir == demo_package / "migrations"


def test_missing_base_raises_clear_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    package_dir = tmp_path / "broken_service"
    (package_dir / "migrations").mkdir(parents=True)
    (package_dir / "__init__.py").write_text("", encoding="utf-8")
    (package_dir / "models.py").write_text(MODELS_WITHOUT_BASE, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    _drop_modules("broken_service")

    with pytest.raises(MigrationConfigError, match="must export 'Base'"):
        build_alembic_config("broken_service", DB_URL)

    _drop_modules("broken_service")


def test_missing_schema_raises_clear_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    package_dir = tmp_path / "schema_less_service"
    (package_dir / "migrations").mkdir(parents=True)
    (package_dir / "__init__.py").write_text("", encoding="utf-8")
    (package_dir / "models.py").write_text(
        "from sqlalchemy.orm import DeclarativeBase\n\n\nclass Base(DeclarativeBase):\n    pass\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    _drop_modules("schema_less_service")

    with pytest.raises(MigrationConfigError, match="make_schema_base"):
        build_alembic_config("schema_less_service", DB_URL)

    _drop_modules("schema_less_service")


def test_unknown_package_raises() -> None:
    with pytest.raises(MigrationConfigError, match="cannot import"):
        build_alembic_config("package_that_does_not_exist", DB_URL)


@pytest.mark.parametrize(
    ("name", "type_", "expected"),
    [
        ("demo_schema", "schema", True),
        ("tg_bot", "schema", False),
        ("public", "schema", False),
        ("widgets", "table", True),
        ("pk_widgets", "unique_constraint", True),
    ],
)
def test_include_name_passes_only_own_schema(name: str, type_: str, expected: bool) -> None:
    include_name: Any = make_include_name("demo_schema")

    assert include_name(name, type_, {"schema_name": None}) is expected


def test_make_schema_base_rejects_empty_schema() -> None:
    with pytest.raises(ValueError, match="schema"):
        make_schema_base("  ")


def test_load_database_url_reads_dotenv_without_overriding_os(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / ".env").write_text(f"DATABASE_URL={DB_URL}\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DATABASE_URL", raising=False)

    assert load_database_url() == DB_URL

    os_url = "postgresql+psycopg://os_user:os-pass@localhost:5432/other_db"
    monkeypatch.setenv("DATABASE_URL", os_url)

    # override=False: значение из окружения процесса остаётся приоритетным.
    assert load_database_url() == os_url


def test_load_database_url_prefers_explicit_argument(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / ".env").write_text(f"DATABASE_URL={DB_URL}\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://os@localhost/db")

    explicit = "postgresql+psycopg://explicit@localhost/db"

    assert load_database_url(explicit) == explicit


def test_load_database_url_fails_without_any_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DATABASE_URL", raising=False)

    with pytest.raises(MigrationConfigError, match="DATABASE_URL is not set"):
        load_database_url()


def test_resolve_target_for_real_tg_bot_package() -> None:
    """Реальный пакет сервиса: схема tg_bot, таблица user_sessions и каталог ревизий."""
    metadata, schema, versions_dir = resolve_target("tg_universal_bot")

    assert schema == "tg_bot"
    assert metadata.schema == "tg_bot"
    assert versions_dir.name == "migrations"
    assert versions_dir.is_dir()

    table = metadata.tables["tg_bot.user_sessions"]
    assert table.primary_key.columns.keys() == ["user_id"]
    assert {"chat_id", "service_code", "active_agent"} <= set(table.columns.keys())

    agent_table = metadata.tables["tg_bot.user_agent_sessions"]
    assert {
        "user_id",
        "agent_name",
        "session_id",
        "last_escalation_id",
        "topic_id",
        "is_escalated",
    } <= set(agent_table.columns.keys())

    revisions = sorted(path for path in versions_dir.glob("*.py") if not path.name.startswith("__"))
    assert revisions, "start migration must be present"
    assert any("user_sessions" in path.read_text(encoding="utf-8") for path in revisions)
