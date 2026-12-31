"""
service/04_serde_pickle — Service side.

PICKLE serialisation (`serde=SerdeFormat.PICKLE`) supports arbitrary Python objects
including dataclasses, Enums, and custom classes.  Both sides must share
the same class definitions (models.py).

Run first, then run 2_client.py.
"""

from daffi import Service, TCPTransport
from models import Order, OrderStatus

service = Service("orders")


@service.callback
def process_order(order: Order) -> Order:
    print(
        f"[service] processing order {order.order_id!r} "
        f"(total: ${order.grand_total:.2f})"
    )
    order.status = OrderStatus.PROCESSING
    return order


if __name__ == "__main__":
    service.start(TCPTransport("0.0.0.0", 5004))
    print("Service running on 0.0.0.0:5004 — press Ctrl+C to stop.")
    service.join()
