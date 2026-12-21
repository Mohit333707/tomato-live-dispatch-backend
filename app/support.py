"""AI support, rule based and grounded in real order data only.

There is no fake LLM here. Every answer comes from internal tool
functions that read the database: get_order, get_rider_location,
compute_eta. If the order id is missing or unknown, the answer says so
plainly and never invents a status. Delay reasons are classified from
real signals: payment pending, no rider assigned, rider offline, rider
far away, or restaurant still preparing.
"""
import time

from . import db, geo


def tool_get_order(order_id):
    return db.get_order(order_id)


def tool_get_rider_location(rider_id):
    if not rider_id:
        return None
    return geo.get_location(rider_id)


def tool_compute_eta(order):
    rider_id = order.get("rider_id")
    if not rider_id:
        return None
    loc = geo.get_location(rider_id)
    if not loc or order.get("customer_lat") is None:
        return None
    return geo.eta_minutes(loc["lat"], loc["lng"], order["customer_lat"], order["customer_lng"])


def classify_delay(order):
    """Return a delay_reason code based only on real order data."""
    if order.get("payment_status") != "paid":
        return "payment_pending"
    status = order["status"]
    if status in ("PLACED", "ACCEPTED"):
        age = time.time() - (order.get("created_at") or time.time())
        if age > 600:
            return "restaurant_slow"
        return "restaurant_preparing"
    if status == "READY":
        if not order.get("rider_id"):
            riders = db.list_users_by_role("rider")
            online = [r for r in riders if geo.is_online(r["id"])]
            if not online:
                return "rider_offline"
            return "no_rider_nearby"
        return "waiting_pickup"
    if status == "PICKED_UP":
        eta = tool_compute_eta(order)
        if eta is not None and eta > 25:
            return "rider_delayed"
        return "on_the_way"
    if status == "DELIVERED":
        return "delivered"
    if status == "CANCELLED":
        return "cancelled"
    return "unknown"


def answer_question(question, order_id):
    q = (question or "").lower()
    if not order_id:
        return {
            "answer": "I need an order id to check. Please share your order id and I will look up its real status.",
            "order_id": None, "status": None, "delay_reason": "missing_order_id",
            "evidence": {"order_found": False},
        }
    order = tool_get_order(order_id)
    if not order:
        return {
            "answer": f"I could not find order {order_id} in our system. Please check the order id and try again.",
            "order_id": order_id, "status": None, "delay_reason": "order_not_found",
            "evidence": {"order_found": False},
        }
    eta = tool_compute_eta(order)
    loc = tool_get_rider_location(order.get("rider_id"))
    reason = classify_delay(order)
    status = order["status"]
    if "late" in q or "why" in q:
        reason_text = {
            "payment_pending": "payment is still pending, so the restaurant has not accepted the order yet.",
            "no_rider_nearby": "no rider nearby has accepted the order yet, dispatch is still offering it to riders.",
            "rider_offline": "riders near the restaurant are offline right now, so dispatch is waiting for an online rider.",
            "restaurant_slow": "the restaurant is taking longer than usual to prepare the food.",
            "restaurant_preparing": "the restaurant is still preparing the food.",
            "rider_delayed": "the rider is on the way but the ETA is longer than usual.",
            "on_the_way": "the rider is on the way, it is not late, the ETA below is live.",
            "waiting_pickup": "a rider is assigned and is heading to the restaurant for pickup.",
            "delivered": "the order is already delivered, so there is no delay.",
            "cancelled": "the order was cancelled.",
        }.get(reason, "the order is being processed.")
        answer = f"Your order {order_id} is {status}. It is delayed because {reason_text}"
    else:
        answer = f"Your order {order_id} is {status}."
        if loc:
            answer += f" Your rider is at latitude {loc['lat']}, longitude {loc['lng']}."
        if eta is not None:
            answer += f" ETA is about {eta} minutes."
        if order.get("rider_id"):
            answer += f" Rider id is {order['rider_id']}."
        elif status in ("PLACED", "ACCEPTED", "READY"):
            answer += " No rider is assigned yet."
    return {
        "answer": answer,
        "order_id": order_id,
        "status": status,
        "payment_status": order.get("payment_status"),
        "rider_id": order.get("rider_id"),
        "rider_lat": loc["lat"] if loc else None,
        "rider_lng": loc["lng"] if loc else None,
        "eta_minutes": eta,
        "delay_reason": reason,
        "evidence": {
            "order_found": True,
            "order_status": status,
            "payment_status": order.get("payment_status"),
            "rider_assigned": bool(order.get("rider_id")),
            "rider_online": geo.is_online(order["rider_id"]) if order.get("rider_id") else False,
        },
    }
