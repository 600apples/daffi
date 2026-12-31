"""
service/12_service_group — two services on one endpoint.

A ServiceGroup starts, joins and stops several services together.  They share
one address and one executor; clients still call each one by its own name.

Run first, then run 2_client.py.
"""

from daffi import Service, ServiceGroup, TCPTransport


class UserService(Service):
    service_name = "users"

    def get_user(self, user_id: int) -> str:
        return f"user-{user_id}"

    def get_count(self) -> int:
        return 3


class OrderService(Service):
    service_name = "orders"

    def place_order(self, user_id: int, item: str) -> str:
        return f"{item} ordered by user-{user_id}"

    def get_count(self) -> int:
        return 7


if __name__ == "__main__":
    group = ServiceGroup(UserService(), OrderService())
    group.start(TCPTransport("127.0.0.1", 5012))
    print("'users' and 'orders' running on 127.0.0.1:5012 — press Ctrl+C to stop.")
    group.join()
