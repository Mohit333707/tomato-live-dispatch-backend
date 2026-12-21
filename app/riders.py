"""Rider routes: location pings, offers list, offer accept."""
import time

from fastapi import APIRouter, Depends, HTTPException

from . import auth, db, dispatch, geo, models, tracking

router = APIRouter()


@router.post("/riders/{rider_id}/location")
async def post_location(rider_id: str, body: models.LocationRequest, user=Depends(auth.get_current_user)):
    lat, lng = body.coords()
    if lat is None or lng is None:
        raise HTTPException(status_code=400, detail="lat and lng are required")
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        raise HTTPException(status_code=400, detail="lat/lng out of range")
    if user["role"] == "rider" and user["id"] != rider_id:
        raise HTTPException(status_code=403, detail="Riders can only update their own location")
    rider = db.get_user(rider_id)
    if not rider:
        raise HTTPException(status_code=404, detail="Rider not found")
    geo.update_location(rider_id, lat, lng)
    db.save_location(rider_id, lat, lng)
    # Push live location to every order this rider is carrying.
    for order in db.list_orders(limit=200):
        if order.get("rider_id") == rider_id and order["status"] in ("READY", "PICKED_UP"):
            eta = None
            if order.get("customer_lat") is not None:
                eta = geo.eta_minutes(lat, lng, order["customer_lat"], order["customer_lng"])
            tracking.publish(order["id"], tracking.tracking_snapshot(order, {"lat": lat, "lng": lng}, eta))
    return {"rider_id": rider_id, "lat": lat, "lng": lng, "online": True, "updated_at": time.time()}


@router.get("/riders/{rider_id}/offers")
async def list_offers(rider_id: str, user=Depends(auth.get_current_user)):
    # Expire stale offers first so the list never shows dead offers.
    db.expire_offers(time.time())
    offers = db.get_offers_for_rider(rider_id)
    return {"offers": [{"offer_id": o["id"], "order_id": o["order_id"]} for o in offers]}


@router.post("/riders/{rider_id}/offers/{offer_id}/accept")
async def accept_offer(rider_id: str, offer_id: str, user=Depends(auth.get_current_user)):
    if user["role"] == "rider" and user["id"] != rider_id:
        raise HTTPException(status_code=403, detail="Riders can only accept their own offers")
    status, payload = dispatch.accept_offer(rider_id, offer_id)
    if status != 200:
        raise HTTPException(status_code=status, detail=payload["message"])
    return payload
