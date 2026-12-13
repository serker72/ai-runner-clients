"""Шаблон Alembic ``env.py``, общий для всех клиентских сервисов.

Запускается только через ``ai-migrate``: все параметры (metadata, schema, database_url)
передаются через ``config.attributes``. Каталог ревизий задаётся ``version_locations``.
"""

from __future__ import annotations

import asyncio

from alembic import context
from sqlalchemy import pool, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from ai_runner_client.db.base import make_include_name

config = context.config
target_metadata = config.attributes["target_metadata"]
schema: str = config.attributes["schema"]
database_url: str = config.attributes["database_url"]
include_name = make_include_name(schema)


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        include_schemas=True,
        include_name=include_name,
        version_table_schema=schema,
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_offline() -> None:
    context.configure(
        url=database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        include_schemas=True,
        include_name=include_name,
        version_table_schema=schema,
        compare_type=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    engine = create_async_engine(database_url, poolclass=pool.NullPool)
    async with engine.connect() as connection:
        # Схема сервиса создаётся до применения ревизий (владелец БД имеет право CREATE SCHEMA).
        await connection.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))
        await connection.commit()
        await connection.run_sync(do_run_migrations)
    await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_async_migrations())
