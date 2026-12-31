"""
service/07_serde_msgpack — Client side.

Uses MSGPACK serialisation to send a dict to the service.
MSGPACK is more efficient than JSON for binary-heavy payloads and is
supported natively in many languages.

Run 1_service.py first.
"""

from daffi import Client, SerdeFormat, TCPTransport

if __name__ == "__main__":
    client = Client(client_name="msgpack-client", serde=SerdeFormat.MSGPACK)
    conn = client.connect(TCPTransport("127.0.0.1", 5007))

    rpc = conn.rpc("records", timeout=5)

    records = [
        {"First_Name": "Alice", "Last_Name": "Smith", "Age": 30},
        {"First_Name": "Bob", "Last_Name": "Jones", "Age": 25},
    ]
    for rec in records:
        result = rpc.transform(rec)
        print(f"full_name: {result.get('full_name')!r}")

    client.stop()
    print("Done.")
