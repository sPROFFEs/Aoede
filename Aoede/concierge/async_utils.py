"""Small async coordination helpers shared by provider integrations."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from typing import Any


async def gather_named(
    calls: Mapping[str, Awaitable[Any]],
    *,
    on_error: Callable[[str, BaseException], None] | None = None,
) -> dict[str, Any]:
    """Run independent calls concurrently and isolate provider failures."""
    if not calls:
        return {}
    names = list(calls)
    values = await asyncio.gather(*(calls[name] for name in names), return_exceptions=True)
    results: dict[str, Any] = {}
    for name, value in zip(names, values, strict=True):
        if isinstance(value, BaseException):
            if on_error:
                on_error(name, value)
            continue
        results[name] = value
    return results


async def shared_read(tasks, key, read, *args, **kwargs):
    """Coalesce concurrent reads, without letting one client cancel other waiters."""
    key = (asyncio.get_running_loop(), key)
    task = tasks.get(key)
    if task is None:
        task = asyncio.create_task(read(*args, **kwargs))
        tasks[key] = task

        def done(finished):
            tasks.pop(key, None)
            if not finished.cancelled():
                finished.exception()

        task.add_done_callback(done)
    return await asyncio.shield(task)
