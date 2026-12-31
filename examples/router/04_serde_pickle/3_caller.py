"""
router/04_serde_pickle — Caller.

Sends Task dataclass objects to the service using PICKLE serialisation
and receives TaskResult objects back.  Also demonstrates broadcast() to
call every running copy of the service.

Run 1_router.py and 2_service.py first.
"""

from daffi import Client, SerdeFormat, TCPTransport
from models import Task, TaskResult, Priority

if __name__ == "__main__":
    caller = Client(client_name="task-caller", serde=SerdeFormat.PICKLE)
    conn = caller.connect(TCPTransport("127.0.0.1", 6004))

    rpc = conn.rpc("tasks", timeout=5)

    tasks = [
        Task("t-001", "hello world", Priority.HIGH),
        Task("t-002", "foo bar baz", Priority.LOW),
    ]
    for task in tasks:
        result: TaskResult = rpc.execute_task(task)
        print(
            f"task {result.task_id}: handled_by={result.handled_by!r}  "
            f"output={result.output!r}  ok={result.success}"
        )

    # broadcast() — every running copy of the service.
    broadcast = conn.broadcast("tasks", timeout=5)
    all_results = broadcast.execute_task(Task("t-broadcast", "broadcast payload"))
    for copy_id, res in all_results.items():
        print(f"[broadcast] {copy_id}: {res.output!r}")

    caller.stop()
    print("Done.")
