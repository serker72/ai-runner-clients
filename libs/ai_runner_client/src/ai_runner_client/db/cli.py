"""Консольная утилита ``ai-migrate`` — единый раннер Alembic для всех сервисов.

Использование::

    ai-migrate <service_package> [--db-url URL] upgrade [revision]
    ai-migrate <service_package> [--db-url URL] downgrade [revision]
    ai-migrate <service_package> [--db-url URL] revision -m "message" [--no-autogenerate]
    ai-migrate <service_package> [--db-url URL] current
    ai-migrate <service_package> [--db-url URL] history
"""

from __future__ import annotations

import argparse
import importlib
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from dotenv import load_dotenv

# Единственный комплект шаблонов Alembic на весь репозиторий.
TEMPLATE_DIR: Path = Path(__file__).resolve().parent / "template"


class MigrationConfigError(RuntimeError):
    """Ошибка конфигурации миграций (не задан DATABASE_URL, нет Base/схемы и т.п.)."""


def find_env_file(start: Path | None = None) -> Path | None:
    """Ищет ближайший ``.env`` от ``start`` (по умолчанию CWD) вверх по дереву."""
    current = (start or Path.cwd()).resolve()
    for directory in (current, *current.parents):
        candidate = directory / ".env"
        if candidate.is_file():
            return candidate
    return None


def load_database_url(explicit: str | None = None, env_file: Path | str | None = None) -> str:
    """Возвращает URL БД: ``--db-url`` → переменные окружения → ``.env``.

    ``load_dotenv(override=False)`` гарантирует приоритет переменных окружения
    контейнера над файлом ``.env``.
    """
    if explicit:
        return explicit
    path = Path(env_file) if env_file is not None else find_env_file()
    if path is not None and path.is_file():
        load_dotenv(path, override=False)
    url = os.getenv("DATABASE_URL")
    if not url:
        raise MigrationConfigError("DATABASE_URL is not set (environment or .env)")
    return url


def _import_models(package_name: str) -> Any:
    try:
        return importlib.import_module(f"{package_name}.models")
    except ModuleNotFoundError as exc:
        raise MigrationConfigError(f"cannot import {package_name}.models: {exc}") from exc


def resolve_target(package_name: str) -> tuple[Any, str, Path]:
    """Возвращает ``(metadata, schema, migrations_dir)`` для пакета сервиса."""
    module = _import_models(package_name)
    base = getattr(module, "Base", None)
    if base is None:
        raise MigrationConfigError(f"{package_name}.models must export 'Base'")
    metadata = base.metadata
    schema = metadata.schema
    if not schema:
        raise MigrationConfigError(f"{package_name}.models.Base must be created via make_schema_base(<schema>)")

    module_file = getattr(module, "__file__", None)
    if not module_file:
        raise MigrationConfigError(f"cannot resolve file path of {package_name}.models")
    module_dir = Path(module_file).resolve().parent
    if hasattr(module, "__path__"):
        # models/ — пакет, каталог ревизий лежит рядом с ним.
        module_dir = module_dir.parent
    return metadata, schema, module_dir / "migrations"


def build_alembic_config(package_name: str, database_url: str) -> Config:
    """Собирает ``alembic.config.Config`` в памяти, без ``alembic.ini``."""
    metadata, schema, versions_dir = resolve_target(package_name)
    versions_dir.mkdir(parents=True, exist_ok=True)

    cfg = Config()
    cfg.set_main_option("script_location", str(TEMPLATE_DIR))
    cfg.set_main_option("version_locations", str(versions_dir))
    cfg.attributes["target_metadata"] = metadata
    cfg.attributes["schema"] = schema
    cfg.attributes["database_url"] = database_url
    return cfg


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ai-migrate", description="Единый раннер Alembic клиентских сервисов")
    parser.add_argument("package", help="Python-пакет сервиса, экспортирующий models.Base")
    parser.add_argument("--db-url", dest="db_url", default=None, help="URL БД (по умолчанию DATABASE_URL)")
    subparsers = parser.add_subparsers(dest="command", required=True)

    upgrade = subparsers.add_parser("upgrade", help="Применить миграции")
    upgrade.add_argument("revision", nargs="?", default="head")

    downgrade = subparsers.add_parser("downgrade", help="Откатить миграции")
    downgrade.add_argument("revision", nargs="?", default="-1")

    revision = subparsers.add_parser("revision", help="Создать новую ревизию")
    revision.add_argument("-m", "--message", required=True)
    revision.add_argument("--no-autogenerate", action="store_true")

    subparsers.add_parser("current", help="Показать текущую ревизию")
    subparsers.add_parser("history", help="Показать историю ревизий")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        database_url = load_database_url(args.db_url)
        cfg = build_alembic_config(args.package, database_url)
    except MigrationConfigError as exc:
        print(f"ai-migrate: error: {exc}", file=sys.stderr)
        return 2

    if args.command == "upgrade":
        command.upgrade(cfg, args.revision)
    elif args.command == "downgrade":
        command.downgrade(cfg, args.revision)
    elif args.command == "current":
        command.current(cfg)
    elif args.command == "history":
        command.history(cfg)
    elif args.command == "revision":
        versions_dir = cfg.get_main_option("version_locations")
        command.revision(
            cfg,
            message=args.message,
            autogenerate=not args.no_autogenerate,
            version_path=versions_dir,
        )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
