"""Test hooks used by the automated evaluation. Enabled ONLY when
EVAL_MODE=true (or ENABLE_EVAL=true). Never enabled by default.
"""
import time

from fastapi import APIRouter, HTTPException

from . import auth, config, db, dispatch, geo, models

router = APIRouter()


@router.post("/eval/actors")
async def create_actors(body: models.EvalActorsRequest):
    if not config.EVAL_MODE:
        raise HTTPException(status_code=403, detail="Eval hooks are disabled. Set EVAL_MODE=true to enable them.")
    near = body.near or {"lat": 12.9716, "lng": 77.5946}
    base_lat = float(near.get("lat", 12.9716))
    base_lng = float(near.get("lng", 77.5946))
    out = {"riders": [], "restaurants": [], "customers": []}
    ts = int(time.time())
    for i in range(body.riders):
        email = f"eval-rider-{ts}-{i}@tomato.live"
        user = auth.register_user(email, "evalpass123", "rider", name=f"Eval Rider {i}")
        dispatch.set_rider_capacity(user["id"], body.rider_capacity)
        # Place riders near the given point, with small deterministic offsets.
        lat = base_lat + (i % 10) * 0.001
        lng = base_lng + (i // 10) * 0.001
        geo.update_location(user["id"], lat, lng)
        out["riders"].append({"id": user["id"], "token": auth.make_token(user), "capacity": body.rider_capacity})
    for i in range(body.restaurants):
        email = f"eval-restaurant-{ts}-{i}@tomato.live"
        user = auth.register_user(email, "evalpass123", "restaurant", name=f"Eval Restaurant {i}")
        out["restaurants"].append({"id": user["id"], "token": auth.make_token(user)})
    for i in range(body.customers):
        email = f"eval-customer-{ts}-{i}@tomato.live"
        user = auth.register_user(email, "evalpass123", "customer", name=f"Eval Customer {i}")
        out["customers"].append({"id": user["id"], "token": auth.make_token(user)})
    return out
