"""Threads that share an object, such as a database session, with the coroutine they work for."""

import asyncio
from collections.abc import Callable
from contextvars import copy_context
from functools import partial
from typing import ParamSpec, TypeVar

P = ParamSpec("P")
T = TypeVar("T")


async def run_to_end(func: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """``asyncio.to_thread`` that is cancelled only once the thread is done.

    A cancelled ``to_thread`` returns at once although its thread goes on, so the caller would
    roll back and close a session that the thread still uses.
    """
    call = partial(copy_context().run, func, *args, **kwargs)
    # Not to_thread: its task could itself be cancelled, by the end of the event loop
    thread = asyncio.get_running_loop().run_in_executor(None, call)
    try:
        return await asyncio.shield(thread)
    except asyncio.CancelledError:
        while not thread.done():
            try:
                await asyncio.wait([thread])
            except asyncio.CancelledError:
                continue  # cancelled again
        if not thread.cancelled():
            thread.exception()  # retrieved: the cancellation is what the caller sees
        raise
