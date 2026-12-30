"""
service/03_class_service — Service side.

Every public method of a class that inherits from Service can be called by
clients.  Not offered are methods marked @local and names that start with _.
The class has an __init__ of its own, so it can hold state.

Run first, then run 2_client.py.
"""

from daffi import Service, TCPTransport, local


class TextService(Service):
    service_name = "text"

    def __init__(self) -> None:
        self._call_count = 0

    def upper(self, text: str) -> str:
        self._call_count += 1
        print(f"[service] upper({text!r})  [call #{self._call_count}]")
        return text.upper()

    def reverse(self, text: str) -> str:
        self._call_count += 1
        print(f"[service] reverse({text!r})  [call #{self._call_count}]")
        return text[::-1]

    def word_count(self, text: str) -> int:
        self._call_count += 1
        print(f"[service] word_count({text!r})  [call #{self._call_count}]")
        return len(text.split())

    @local
    def reset(self):
        """Not offered to clients; only callable in this process."""
        self._call_count = 0


if __name__ == "__main__":
    service = TextService()
    service.start(TCPTransport("0.0.0.0", 5003))
    print("Service running on 0.0.0.0:5003 — press Ctrl+C to stop.")
    service.join()
