"""
service/01_rpc — Client side.

Connects to the service and calls it: conn.rpc() names the service, then
comes the method. The call blocks until the result is there.

Run 1_service.py first.
"""

from daffi import Client, TCPTransport

if __name__ == "__main__":
    client = Client(client_name="calc-client")
    conn = client.connect(TCPTransport("127.0.0.1", 5001))

    calc = conn.rpc("calc", timeout=5)

    result = calc.add(3, 4)
    print(f"add(3, 4) = {result}")

    result = calc.add(10, 20)
    print(f"add(10, 20) = {result}")

    client.stop()
    print("Done.")
