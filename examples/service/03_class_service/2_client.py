"""
service/03_class_service — Client side.

Calls the three public methods of the 'text' service.
The @local 'reset' method is NOT remotely callable and is omitted.

Run 1_service.py first.
"""

from daffi import Client, TCPTransport

SENTENCES = [
    "the quick brown fox",
    "jumps over the lazy dog",
    "daffi makes remote calls simple",
]

if __name__ == "__main__":
    client = Client(client_name="text-client")
    conn = client.connect(TCPTransport("127.0.0.1", 5003))

    rpc = conn.rpc("text", timeout=5)

    for sentence in SENTENCES:
        print(f"\noriginal   : {sentence!r}")
        print(f"upper      : {rpc.upper(sentence)!r}")
        print(f"reverse    : {rpc.reverse(sentence)!r}")
        print(f"word_count : {rpc.word_count(sentence)}")

    client.stop()
    print("\nDone.")
