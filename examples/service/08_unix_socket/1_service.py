"""
service/08_unix_socket — Service side.

Unix domain sockets are faster than TCP for same-machine communication
because they bypass the network stack entirely.  Pass a UnixTransport.

Linux / macOS only.

Run first, then run 2_client.py.
"""

from daffi import Service, UnixTransport

SOCK = "/tmp/daffi_example.sock"

service = Service("health")


@service.callback
def ping(msg: str) -> str:
    print(f"[service] ping({msg!r})")
    return f"pong: {msg}"


if __name__ == "__main__":
    service.start(UnixTransport(SOCK))
    print(f"Service listening on unix://{SOCK} — press Ctrl+C to stop.")
    service.join()
