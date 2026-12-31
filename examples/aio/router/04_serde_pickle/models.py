"""
Shared data models for the router PICKLE serialisation example.

Both 2_service.py and 3_caller.py import from this module.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class Priority(Enum):
    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"


@dataclass
class Task:
    task_id: str
    payload: str
    priority: Priority = Priority.NORMAL


@dataclass
class TaskResult:
    task_id: str
    handled_by: str  # The copy of the service that did it.
    output: str
    success: bool = True
