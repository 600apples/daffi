"""
router/11_service_group — Caller.

Run 1_router.py and 2_services.py first.
"""

from daffi import Client, SerdeFormat, TCPTransport

if __name__ == "__main__":
    caller = Client(
        client_name="caller",
        serde=SerdeFormat.JSON,  # For every call that does not name its own.
    )
    conn = caller.connect(TCPTransport("127.0.0.1", 6011))
    conn.wait_for_services("users", "orders", "health", timeout=30)

    # rpc() calls one running copy of the service; several copies take turns.
    print(conn.rpc("health", timeout=5).ping())
    print(
        conn.rpc("orders", timeout=5, serde=SerdeFormat.MSGPACK).place_order(1, "book")
    )

    # broadcast() calls every running copy of the service: {<id>: "Bob"}
    print(conn.broadcast("users", timeout=5).get_user(2))

    # bind() saves repeating the service name.
    users = conn.bind("users")
    print(users.rpc(timeout=5).get_user(1))
    print(users.broadcast(timeout=5).get_user(1))

    caller.stop()
