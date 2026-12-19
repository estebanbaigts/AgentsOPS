"""Runs a task's coroutine on a fresh event loop with resources made for that loop only.

Engines and HTTP clients bind to the loop that opened them, so nothing outlives a run.
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from sqlalchemy.pool import NullPool

from agentops_server.core.config import Settings, get_settings
from agentops_server.db.database import Database
from agentops_server.modules.llm.registry import Registry, build_registry, close_registry


@dataclass(frozen=True)
class Resources:
    settings: Settings
    db: Database
    llm: Registry | None


def run[T](coro_factory: Callable[[Resources], Awaitable[T]], *, llm: bool = False) -> T:
    async def main() -> T:
        settings = get_settings()
        db = Database(settings, poolclass=NullPool)
        registry = build_registry(settings) if llm else None
        try:
            return await coro_factory(Resources(settings, db, registry))
        finally:
            if registry is not None:
                await close_registry(registry)
            await db.dispose()

    return asyncio.run(main())
