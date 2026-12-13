"""Единый базовый класс моделей сервиса и фабрика асинхронных сессий."""

from __future__ import annotations

from collections.abc import Callable

from sqlalchemy import MetaData
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

NAMING_CONVENTION: dict[str, str] = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


def make_schema_base(schema: str) -> type[DeclarativeBase]:
    """Создаёт базовый класс моделей сервиса с ``MetaData(schema=...)``.

    Все таблицы сервиса попадают в собственную PostgreSQL-схему, а имена
    констрейнтов строятся по единому ``NAMING_CONVENTION``.
    """
    if not schema or not schema.strip():
        raise ValueError("schema must be a non-empty identifier")
    metadata = MetaData(schema=schema, naming_convention=NAMING_CONVENTION)
    return type(
        "Base",
        (DeclarativeBase,),
        {"metadata": metadata, "__module__": __name__, "__qualname__": "Base"},
    )


def make_include_name(schema: str) -> Callable[[str | None, str, dict[str, str | None] | None], bool]:
    """Строит фильтр ``include_name`` для ``autogenerate``: пропускает только свою схему."""

    def include_name(
        name: str | None,
        type_: str,
        parent_names: dict[str, str | None] | None,
    ) -> bool:
        if type_ == "schema":
            return name == schema
        return True

    return include_name


def create_session_factory(
    database_url: str,
    *,
    echo: bool = False,
    pool_pre_ping: bool = True,
) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:
    """Создаёт ``AsyncEngine`` (psycopg v3) и фабрику сессий для сервиса.

    ``database_url`` должен использовать драйвер ``postgresql+psycopg://`` —
    его SQLAlchemy 2.0 подхватывает в ``create_async_engine`` как асинхронный.
    """
    engine = create_async_engine(database_url, echo=echo, pool_pre_ping=pool_pre_ping)
    return engine, async_sessionmaker(engine, expire_on_commit=False)
