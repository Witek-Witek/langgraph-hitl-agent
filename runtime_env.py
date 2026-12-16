import asyncio
import selectors
import sys


def selector_loop_factory():
    """Windows: psycopg async does not work on ProactorEventLoop (the default since 3.8).
    Return a selector-loop factory on Windows, None elsewhere.
    Cost: the selector loop does not support subprocesses.
    """
    if sys.platform == "win32":
        return lambda: asyncio.SelectorEventLoop(selectors.SelectSelector())
    return None