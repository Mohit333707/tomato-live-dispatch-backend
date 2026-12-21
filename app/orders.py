"""Order routes: create (idempotent), status state machine, get, track."""
import asyncio
import json
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

from . import auth, db, dispatch, geo, models, tracking

router = APIRouter()

# PLACED -> ACCEPTED -> READY -> PICKED_UP -> DELIVERED, plus cancellation.
ALLOWED = {
    "PLACED": {"ACCEPTED", "CANCELLED"},
    "ACCEPTED": {"READY", "CANCELLED"},
    "READY": {"PICKED_UP", "CANCELLED"},
    "PICKED_UP": {"DELIVERED"},
    "DELIVERED": set(),
    "CANCELLED": set(),
}


def _total(body):
    if body.total is not None:
        return float(body.total)
    return sum(float(i.price) * int(i.qty) for i in body.items)


@router.post("/orders")
async def create_order(body: models.CreateOrderRequest, request: Request, user=Depends(auth.get_current_user)):
    if user["role"] not in ("customer", "admin"):
        raise HTTPException(status_code=403, detail="Only customers can create orders")
    idem_key = request.headers.get("Idempotency-Key") or request.headers.get("idempotency-key")
    if idem_key:
        existing = db.get_order_by_idempotency(idem_key, user["id"])
        if existing:
            return models.order_json(existing)
    restaurant_id = body.restaurant_id
    if not restaurant_id:
        # Default: first restaurant user, or the customer themself as placeholder.
        restaurants = db.list_users_by_role("restaurant")
        restaurant_id = restaurants[0]["id"] if restaurants else user["id"]
    rlat = body.restaurant_lat if body.restaurant_lat is not None else (body.lat or 12.9716)
    rlng = body.restaurant_lng if body.restaurant_lng is not None else (body.lng or 77.5946)
    clat = body.customer_lat if body.customer_lat is not None else rlat + 0.01
    clng = body.customer_lng if body.customer_lng is not None else rlng + 0.01
    items = [i.model_dump() for i in body.items]
    order = db.create_order(user["id"], restaurant_id, _total(body), items, rlat, rlng, clat, clng, idem_key)
    return models.order_json(order)


@router.get("/orders/{order_id}")
async def get_order(order_id: str, request: Request):
    order = db.get_order(order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    return models.order_json(order)


@router.post("/orders/{order_id}/status")
async def change_status(order_id: str, body: models.StatusRequest, user=Depends(auth.get_current_user)):
    target = body.target()
    if not target:
        raise HTTPException(status_code=400, detail="Provide a status")
    order = db.get_order(order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    current = order["status"]
    if target not in ALLOWED.get(current, set()):
        raise HTTPException(
            status_code=409,
            detail=f"Illegal transition {current} -> {target}. Legal next states: {sorted(ALLOWED.get(current, set()))}",
        )
    # Payment gate (M6): ACCEPTED needs a successful payment first.
    if target == "ACCEPTED" and order.get("payment_status") != "paid":
        raise HTTPException(
            status_code=402,
            detail="Payment pending. The order can only be accepted after the payment webhook confirms payment succeeded.",
        )
    if target == "PICKED_UP" and not order.get("rider_id"):
        raise HTTPException(status_code=409, detail="No rider assigned yet, cannot pick up")
    updated = db.update_order(order_id, status=target)
    tracking.publish(order_id, {"type": "status_changed", "order_id": order_id, "status": target})
    if target == "READY":
        # Async dispatch, never inside this HTTP request. Start the worker
        # here too, so it runs even if the startup event was skipped.
        dispatch.start_background_tasks()
        dispatch.enqueue(order_id)
    return models.order_json(updated)


@router.get("/orders/{order_id}/track")
async def track_order(order_id: str, request: Request):
    order = db.get_order(order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    async def gen():
        q = tracking.subscribe(order_id)
        try:
            # Send current snapshot immediately.
            loc = geo.get_location(order["rider_id"]) if order.get("rider_id") else None
            eta = None
            if loc and order.get("customer_lat") is not None:
                eta = geo.eta_minutes(loc["lat"], loc["lng"], order["customer_lat"], order["customer_lng"])
            yield tracking.sse_event(tracking.tracking_snapshot(order, loc, eta))
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(q.get(), timeout=5)
                    # Enrich rider location events with fresh ETA.
                    if event.get("type") in ("location", "status_changed", "rider_assigned"):
                        fresh = db.get_order(order_id) or order
                        loc2 = geo.get_location(fresh["rider_id"]) if fresh.get("rider_id") else None
                        eta2 = None
                        if loc2 and fresh.get("customer_lat") is not None:
                            eta2 = geo.eta_minutes(loc2["lat"], loc2["lng"], fresh["customer_lat"], fresh["customer_lng"])
                        event = tracking.tracking_snapshot(fresh, loc2, eta2)
                    yield tracking.sse_event(event)
                except asyncio.TimeoutError:
                    yield ": heartbeat\n\n"
        finally:
            tracking.unsubscribe(order_id, q)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "Connection": "keep-alive"})
