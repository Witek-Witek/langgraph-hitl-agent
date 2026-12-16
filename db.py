import os
from contextlib import asynccontextmanager

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg_pool import AsyncConnectionPool
from psycopg import AsyncConnection
from psycopg.rows import DictRow, dict_row


def _db_uri() -> str:
    uri = os.environ.get("DATABASE_URL")
    if not uri:
        raise RuntimeError("DATABASE_URL is not set — add the connection string to .env.")
    return uri


@asynccontextmanager
async def checkpointer_single():
    """CLI: one connection per session."""
    async with AsyncPostgresSaver.from_conn_string(_db_uri()) as cp:
        await cp.setup()
        yield cp


@asynccontextmanager
async def open_pool(min_size: int = 1, max_size: int = 10):
    """Pool shared by the checkpointer, thread registry and run log."""
    async with AsyncConnectionPool(
        conninfo=_db_uri(),
        min_size=min_size,
        max_size=max_size,
        kwargs={"autocommit": True, "row_factory": dict_row},
        connection_class=AsyncConnection[DictRow],
    ) as pool:
        yield pool


async def make_checkpointer(pool) -> AsyncPostgresSaver:
    cp = AsyncPostgresSaver(pool)
    await cp.setup()
    return cp


@asynccontextmanager
async def checkpointer_pooled(min_size: int = 1, max_size: int = 10):
    """Pooled checkpointer only — for entry points that don't need the thread registry."""
    async with open_pool(min_size, max_size) as pool:
        yield await make_checkpointer(pool)