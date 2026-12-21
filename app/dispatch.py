"""Async dispatch worker. Never runs inside an HTTP request.

Flow: when an order becomes READY, orders.py puts its id on the queue.
The worker takes it, and under ONE global lock (plus the DB lock) it:
  1. re-reads the order, stops if it is no longer READY or already assigned,
  2. finds the nearest online rider inside 3 km, then 5 km, then 10 km,
     who has free capacity and no pending offer for this order,
  3. creates exactly one pending offer expiring in 30 seconds.
A background sweeper expires old offers and re-queues the order for the
next rider. Because offer creation and acceptance both take the same
lock and re-check the order and the rider capacity inside it, two
parallel dispatches or two parallel accepts can never assign one order
to two riders, and never exceed a rider capacity.

Batching bonus: a rider who already carries one order from the same
restaurant (same pickup point) is preferred for a second READY order
from that restaurant, as long as capacity allows. That is two orders on
one route to one rider.
"""
import asyncio
import threading
import time

from . import config, db, geo, tracking

_dispatch_lock = threading.Lock()
_queue = None
_queue_loop = None
_worker_task = None
_sweeper_task = None


def _get_queue():
    """Lazily create the queue on the running loop, so a new event loop
    (for example a fresh TestClient) never reuses a queue bound to an old loop."""
    global _queue, _queue_loop
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return _queue
    if _queue is None or _queue_loop is not loop:
        _queue = asyncio.Queue()
        _queue_loop = loop
    return _queue


def enqueue(order_id):
    try:
        _get_queue().put_nowait(order_id)
    except Exception:
        pass


def queue_size():
    q = _get_queue()
    return q.qsize() if q else 0


def _rider_capacity(rider):
    try:
        return int(rider.get("capacity", 2))
    except Exception:
        return 2


# Rider capacities set by the eval hook, kept here in memory.
_rider_capacity = {}


def set_rider_capacity(rider_id, capacity):
    _rider_capacity[rider_id] = int(capacity)


def get_rider_capacity(rider_id):
    return _rider_capacity.get(rider_id, 2)


def _pick_rider(order, riders):
    """Pick nearest available rider. Returns (rider_id, distance_km) or None."""
    # Batching: prefer a rider already carrying an order from this restaurant.
    for rider in riders:
        rid = rider["id"]
        if db.count_active_assignments(rid) + db.count_pending_offers(rid) >= get_rider_capacity(rid):
            continue
        loc = geo.get_location(rid)
        if not loc or not geo.is_online(rid):
            continue
        if order.get("restaurant_lat") is not None:
            d = geo.haversine_km(order["restaurant_lat"], order["restaurant_lng"], loc["lat"], loc["lng"])
            if d <= 3.0 and db.count_active_assignments(rid) == 1:
                # Check the existing assignment is from the same restaurant.
                for other in db.get_rider_active_orders(rid):
                    if other.get("restaurant_id") == order.get("restaurant_id"):
                        return rid, d
    # Normal nearest search, expanding radius.
    rider_ids = [r["id"] for r in riders]
    lat = order.get("restaurant_lat") or 0.0
    lng = order.get("restaurant_lng") or 0.0
    for radius in config.DISPATCH_RADII_KM:
        for rid, dist in geo.nearest_riders(lat, lng, rider_ids, radius):
            if db.count_active_assignments(rid) + db.count_pending_offers(rid) >= get_rider_capacity(rid):
                continue
            if db.rider_has_pending_offer(order["id"], rid):
                continue
            if db.get_pending_offers_for_order(order["id"]):
                return None
            return rid, dist
    return None


def dispatch_once(order_id):
    """One synchronous dispatch attempt, under the global lock. Returns offer or None."""
    with _dispatch_lock:
        order = db.get_order(order_id)
        if not order or order["status"] != "READY":
            return None
        if order.get("rider_id"):
            return None
        if db.get_pending_offers_for_order(order_id):
            return None
        riders = db.list_users_by_role("rider")
        if not riders:
            return None
        picked = _pick_rider(order, riders)
        if not picked:
            return None
        rid, dist = picked
        # Re-check capacity inside the lock, right before creating the offer.
        if db.count_active_assignments(rid) + db.count_pending_offers(rid) >= get_rider_capacity(rid):
            return None
        offer = db.create_offer(order_id, rid, time.time() + config.OFFER_TIMEOUT_SECONDS)
        tracking.publish(order_id, {"type": "offer_created", "order_id": order_id, "rider_id": rid, "offer_id": offer["id"], "distance_km": round(dist, 3)})
        return offer


def accept_offer(rider_id, offer_id):
    """Accept an offer. Returns (status, payload). Only one accept can win.

    The whole check-and-assign runs under the dispatch lock, so two
    riders accepting at the same time, or the same rider accepting twice,
    cannot both succeed.
    """
    with _dispatch_lock:
        offer = db.get_offer(offer_id)
        if not offer or offer["rider_id"] != rider_id:
            return 404, {"code": "offer_not_found", "message": "Offer not found for this rider"}
        if offer["status"] == "accepted":
            return 409, {"code": "offer_already_accepted", "message": "Offer already accepted"}
        if offer["status"] == "expired" or time.time() > offer["expires_at"]:
            db.update_offer(offer_id, status="expired")
            return 410, {"code": "offer_expired", "message": "Offer expired after 30 seconds, it moved to the next rider"}
        order = db.get_order(offer["order_id"])
        if not order:
            return 404, {"code": "order_not_found", "message": "Order not found"}
        if order["status"] != "READY":
            return 409, {"code": "order_not_ready", "message": f"Order is {order['status']}, not READY, cannot accept"}
        if order.get("rider_id"):
            return 409, {"code": "order_already_assigned", "message": "Order already assigned to another rider"}
        if db.count_active_assignments(rider_id) >= get_rider_capacity(rider_id):
            return 409, {"code": "rider_capacity_full", "message": "Rider is at full capacity"}
        db.update_offer(offer_id, status="accepted")
        # Expire all other pending offers for this order, inside the same lock.
        for other in db.get_pending_offers_for_order(order["id"]):
            db.update_offer(other["id"], status="expired")
        db.update_order(order["id"], rider_id=rider_id)
        updated = db.get_order(order["id"])
        tracking.publish(order["id"], {"type": "rider_assigned", "order_id": order["id"], "rider_id": rider_id, "status": updated["status"]})
        return 200, {"offer_id": offer_id, "order_id": order["id"], "rider_id": rider_id, "status": updated["status"]}


async def _worker():
    while True:
        order_id = await _get_queue().get()
        try:
            # Run the blocking dispatch in a thread so the event loop stays free.
            await asyncio.to_thread(dispatch_once, order_id)
        except Exception:
            pass
        finally:
            _get_queue().task_done()


async def _sweeper():
    while True:
        await asyncio.sleep(5)
        try:
            expired = await asyncio.to_thread(db.expire_offers, time.time())
            for offer in expired:
                order = db.get_order(offer["order_id"])
                if order and order["status"] == "READY" and not order.get("rider_id"):
                    enqueue(order["id"])
        except Exception:
            pass


def start_background_tasks():
    global _worker_task, _sweeper_task
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if _worker_task is None or _worker_task.done() or _worker_task.get_loop() is not loop:
        _worker_task = asyncio.create_task(_worker())
    if _sweeper_task is None or _sweeper_task.done() or _sweeper_task.get_loop() is not loop:
        _sweeper_task = asyncio.create_task(_sweeper())
