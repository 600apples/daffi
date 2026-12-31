"""
router/04_serde_pickle — Service.

Receives Task dataclass instances via PICKLE and returns TaskResult.

Start 1_router.py first, then this, then 3_caller.py.
"""

import os
from daffi import Service, TCPTransport
from models import Task, TaskResult

# Tells the running copies of this service apart in the output.
COPY = f"copy-{os.getpid()}"

service = Service("tasks")


@service.callback
def execute_task(task: Task) -> TaskResult:
    print(
        f"[{COPY}] execute_task id={task.task_id!r} " f"priority={task.priority.value}"
    )
    output = f"processed: {task.payload.upper()}"
    return TaskResult(task_id=task.task_id, handled_by=COPY, output=output)


if __name__ == "__main__":
    service.connect_to_router(TCPTransport("127.0.0.1", 6004))
    print(f"Service {service.service_name!r} connected — press Ctrl+C to stop.")
    service.join()
