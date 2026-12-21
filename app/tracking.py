"""Live tracking pub/sub. SSE and WebSocket subscribers register here.

When a rider pings or an order changes status, dispatch and the rider
routes call publish(order_id, event). Each subscriber has its own
asyncio.Queue, so a slow client can never block dispatch or other clients.
"""
import asyncio
import json
import time

_subscribers = {}  # order_id -> set of asyncio.Queue


def subscribe(order_id):
    q = asyncio.Queue(maxsize=100)
    _subscribers.setdefault(order_id, set()).add(q)
    return q


def unsubscribe(order_id, q):
    s = _subscribers.get(order_id)
    if s and q in s:
        s.discard(q)
    if s is not None and not s:
        _subscribers.pop(order_id, None)


def publish(order_id, event):
    for q in list(_subscribers.get(order_id, set())):
        try:
            q.put_nowait(event)
        except asyncio.QueueFull:
            pass


def sse_event(data):
    return f"data: {json.dumps(data)}\n\n"


def tracking_snapshot(order, rider_loc=None, eta_minutes=None):
    return {
        "type": "tracking",
        "order_id": order["id"],
        "status": order["status"],
        "payment_status": order.get("payment_status"),
        "rider_id": order.get("rider_id"),
        "rider_lat": rider_loc["lat"] if rider_loc else None,
        "rider_lng": rider_loc["lng"] if rider_loc else None,
        "eta_minutes": eta_minutes,
        "timestamp": time.time(),
    }
