"""
Lightweight helper functions used throughout the daffi package.
"""

import types
from uuid import uuid4
from collections.abc import Iterable
from typing import Callable, Any


def uuid() -> int:
    """Return a random 32-bit unsigned integer UUID."""
    return uuid4().int & (1 << 32) - 1


def string_uuid() -> str:
    """Return a random UUID as a short hex string (e.g. ``'0x3f2a1c08'``)."""
    return hex(uuid())


# Handshake member names and method names are at most this many bytes.
MAX_NAME_LEN = 64


def generated_member_name(hostname: str) -> str:
    """``hostname-0x…``, shortened so the handshake accepts it.

    The random suffix is kept in full. A long hostname is cut to leave room.
    """
    suffix = string_uuid()
    host = hostname or "localhost"
    room = MAX_NAME_LEN - 1 - len(suffix.encode())
    raw = host.encode()
    if len(raw) > room:
        host = raw[:room].decode("utf-8", "ignore") or "x"
    return f"{host}-{suffix}"


def is_lambda_function(obj: Any) -> bool:
    """Return ``True`` if *obj* is an anonymous lambda function."""
    return isinstance(obj, types.LambdaType) and obj.__name__ == "<lambda>"


def iterable(obj: Any) -> bool:
    """Return ``True`` if *obj* is a non-string, non-bytes, non-dict iterable."""
    return isinstance(obj, Iterable) and not isinstance(obj, (str, bytes, dict))
