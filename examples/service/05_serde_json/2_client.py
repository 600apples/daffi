"""
service/05_serde_json — Client side.

Sends a plain Python dict using JSON serialisation.
JSON is language-agnostic — the same service can be called from Go, Rust,
or any other language that can speak daffi's wire protocol.

Run 1_service.py first.
"""

from daffi import Client, SerdeFormat, TCPTransport

CART = {
    "customer": "Bob",
    "items": [
        {"name": "Apple", "price": 0.99, "qty": 6},
        {"name": "Banana", "price": 0.49, "qty": 10},
        {"name": "Cherry", "price": 2.99, "qty": 2},
    ],
}

if __name__ == "__main__":
    client = Client(client_name="json-client", serde=SerdeFormat.JSON)
    conn = client.connect(TCPTransport("127.0.0.1", 5005))

    rpc = conn.rpc("carts", timeout=5)
    summary = rpc.summarise(CART)
    print(f"summary: {summary}")

    client.stop()
    print("Done.")
