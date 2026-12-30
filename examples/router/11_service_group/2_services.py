"""
router/11_service_group — three services in one process.

A service is a class that inherits from Service, or a few functions given to
one.  Each has its own name.  A ServiceGroup runs several of them on one
connection to the Router.

Start 1_router.py first, then this, then 3_caller.py.
"""

from daffi import Service, ServiceGroup, TCPTransport


class UserService(Service):
    service_name = "users"  # Without this it would be "UserService".

    def __init__(self, names: dict[int, str]) -> None:
        self._names = names

    def get_user(self, user_id: int) -> str:
        return self._names[user_id]


class OrderService(Service):
    def __init__(self, service_name: str) -> None:
        super().__init__(service_name=service_name)

    def place_order(self, user_id: int, item: str) -> str:
        return f"{item} ordered by user {user_id}"


health = Service("health")


@health.callback
def ping() -> str:
    return "pong"


if __name__ == "__main__":
    group = ServiceGroup(
        UserService({1: "Alice", 2: "Bob"}),
        OrderService("orders"),
        health,
    )
    group.connect_to_router(TCPTransport("127.0.0.1", 6011))
    print("'users', 'orders' and 'health' connected — press Ctrl+C to stop.")
    group.join()
