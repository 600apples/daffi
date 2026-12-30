"""
service/12_service_group — Client side.

Run 1_services.py first.
"""

from daffi import Client, TCPTransport

if __name__ == "__main__":
    client = Client(client_name="caller")
    conn = client.connect(TCPTransport("127.0.0.1", 5012))

    print(conn.rpc("users", timeout=5).get_user(1))
    print(conn.rpc("orders", timeout=5).place_order(1, "book"))

    # Both services have a get_count(); they are two different methods.
    print(conn.rpc("users", timeout=5).get_count())  # 3
    print(conn.rpc("orders", timeout=5).get_count())  # 7

    client.stop()
