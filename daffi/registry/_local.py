from typing import Any, Callable


def local(fn: Callable[..., Any] = None):
    """Keep a public method of a :class:`~daffi.Service` to this process:
    remote callers are not offered it.  Works as ``@local`` and ``@local()``."""

    def dec(fn: Callable[..., Any]):
        # A staticmethod or classmethod is judged by the function inside it.
        getattr(fn, "__func__", fn).local = True
        return fn

    return dec if fn is None else dec(fn)
