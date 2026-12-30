"""
The callables a service offers, and the rules for what it may offer.
"""

from __future__ import annotations

import inspect
from typing import Any, Callable

from daffi.exceptions import InitializationError
from daffi.utils.misc import is_lambda_function


class Executor:
    """One method of a service under its full name, ``<service>.<method>``,
    and the workers of that service, which run it."""

    __slots__ = ("func", "name", "workers", "is_coroutine")

    def __init__(self, func: Callable[..., Any], name: str, workers: Any) -> None:
        self.func = func
        self.name = name
        self.workers = workers
        self.is_coroutine = inspect.iscoroutinefunction(func)

    def __str__(self) -> str:
        return repr(self.name)

    __repr__ = __str__

    def __call__(self, *args, **kwargs):
        return self.func(*args, **kwargs)


def check_method(func: Callable[..., Any], name: str) -> None:
    """Refuse a function that cannot be offered as *name*.

    Raises:
        InitializationError: If it cannot be offered.
    """
    problem = None
    if is_lambda_function(func):
        problem = "is a lambda — use a named function"
    elif inspect.isgeneratorfunction(func) or inspect.isasyncgenfunction(func):
        problem = "is a generator (uses yield) — use a regular or async function"
    if problem:
        raise InitializationError(f"Not supported. {name!r} {problem} instead.")
    if name.startswith("_"):
        raise InitializationError(
            f"{name!r} is private: names that start with '_' are never offered"
        )
