"""Geography helpers and the in-memory rider location store.

Location pings arrive every 5 seconds, so they must be cheap. The live
positions live in a plain dict in memory (O(1) write, no DB round trip per
ping), while a SQLite history table keeps an audit trail. If REDIS_URL is
set, the same positions could be mirrored to Redis GEO, but the in-memory
store is the source of truth here, which keeps the app runnable with no
external service. Nearest-rider search is a linear scan with haversine,
which is fast enough for the expected scale (hundreds of riders) and is
documented as the tradeoff in ARCHITECTURE.md.
"""
import math
import threading
import time

EARTH_RADIUS_KM = 6371.0

_lock = threading.Lock()
# rider_id -> {"lat": float, "lng": float, "updated_at": float}
_locations = {}


def haversine_km(lat1, lng1, lat2, lng2):
    """Distance in km between two lat/lng points."""
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dlat = math.radians(lat2 - lat1)
    dlng = math.radians(lng2 - lng1)
    a = math.sin(dlat / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlng / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(a))


def update_location(rider_id, lat, lng):
    with _lock:
        _locations[rider_id] = {"lat": float(lat), "lng": float(lng), "updated_at": time.time()}


def get_location(rider_id):
    with _lock:
        return dict(_locations[rider_id]) if rider_id in _locations else None


def is_online(rider_id, offline_seconds=60):
    loc = get_location(rider_id)
    if not loc:
        return False
    return (time.time() - loc["updated_at"]) <= offline_seconds


def nearest_riders(lat, lng, rider_ids, max_km, limit=500):
    """Return [(rider_id, distance_km)] sorted nearest first, within max_km."""
    out = []
    now = time.time()
    with _lock:
        snapshot = {rid: dict(v) for rid, v in _locations.items()}
    for rid in rider_ids:
        loc = snapshot.get(rid)
        if not loc:
            continue
        if (now - loc["updated_at"]) > 60:
            continue
        d = haversine_km(lat, lng, loc["lat"], loc["lng"])
        if d <= max_km:
            out.append((rid, d))
    out.sort(key=lambda x: x[1])
    return out[:limit]


def eta_minutes(rider_lat, rider_lng, dest_lat, dest_lng, speed_kmh=30.0):
    """ETA in minutes at average speed, minimum 1 minute."""
    d = haversine_km(rider_lat, rider_lng, dest_lat, dest_lng)
    return max(1, round((d / speed_kmh) * 60))


def clear_all():
    with _lock:
        _locations.clear()
