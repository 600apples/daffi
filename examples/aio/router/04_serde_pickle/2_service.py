"""
aio/router/04_serde_pickle — Service (async).

Receives Task dataclass instances via PICKLE and returns TaskResult.
The async callback can await I/O (e.g. a database write) without
blocking the event loop.

Start 1_router.py first, then this, then 3_caller.py.
"""

import asyncio
import os
from daffi import TCPTransport
from daffi.aio import AsyncService
from models import Task, TaskResult

# Tells the running copies of this service apart in the output.
COPY = f"copy-{os.getpid()}"

service = AsyncService("tasks")


@service.callback
async def execute_task(task: Task) -> TaskResult:
    print(
        f"[{COPY}] execute_task id={task.task_id!r} " f"priority={task.priority.value}"
    )
    await asyncio.sleep(0)
    output = f"processed: {task.payload.upper()}"
    return TaskResult(task_id=task.task_id, handled_by=COPY, output=output)


async def main():
    await service.connect_to_router(TCPTransport("127.0.0.1", 6004))
    print(f"Service {service.service_name!r} connected — press Ctrl+C to stop.")
    await service.join()


if __name__ == "__main__":
    asyncio.run(main())
