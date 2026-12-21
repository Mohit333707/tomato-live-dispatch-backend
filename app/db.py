"""SQLite storage. One file database, no external DB needed to run.

All writes go through a single re-entrant lock so concurrent requests
cannot interleave a check and a write. That lock is the core of the
double-assignment protection, together with the dispatch lock in
dispatch.py. SQLite runs in WAL mode for concurrent readers.
"""
import json
import sqlite3
import threading
import time
import uuid

from . import config

_lock = threading.RLock()
_conn = None


def _connect():
    global _conn
    if _conn is None:
        _conn = sqlite3.connect(config.DB_PATH, check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL")
        _conn.execute("PRAGMA foreign_keys=ON")
    return _conn


def init_db():
    with _lock:
        c = _connect()
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY, email TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL, salt TEXT NOT NULL,
                role TEXT NOT NULL, name TEXT, created_at REAL
            );
            CREATE TABLE IF NOT EXISTS orders (
                id TEXT PRIMARY KEY, customer_id TEXT, restaurant_id TEXT,
                rider_id TEXT, status TEXT NOT NULL, payment_status TEXT NOT NULL DEFAULT 'pending',
                total REAL NOT NULL DEFAULT 0, items_json TEXT DEFAULT '[]',
                restaurant_lat REAL, restaurant_lng REAL,
                customer_lat REAL, customer_lng REAL,
                idempotency_key TEXT, created_at REAL, updated_at REAL
            );
            CREATE INDEX IF NOT EXISTS idx_orders_idem ON orders(idempotency_key);
            CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);
            CREATE TABLE IF NOT EXISTS offers (
                id TEXT PRIMARY KEY, order_id TEXT NOT NULL, rider_id TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                expires_at REAL NOT NULL, created_at REAL
            );
            CREATE INDEX IF NOT EXISTS idx_offers_order ON offers(order_id);
            CREATE INDEX IF NOT EXISTS idx_offers_rider ON offers(rider_id);
            CREATE TABLE IF NOT EXISTS rider_locations (
                id INTEGER PRIMARY KEY AUTOINCREMENT, rider_id TEXT NOT NULL,
                lat REAL NOT NULL, lng REAL NOT NULL, created_at REAL
            );
            CREATE TABLE IF NOT EXISTS webhook_events (
                id TEXT PRIMARY KEY, type TEXT, order_id TEXT,
                amount REAL, processed_at REAL
            );
            """
        )
        c.commit()


def new_id(prefix):
    return prefix + "_" + uuid.uuid4().hex[:12]


def now():
    return time.time()


# Users
def create_user(email, password_hash, salt, role, name=None):
    with _lock:
        c = _connect()
        uid = new_id("user")
        c.execute(
            "INSERT INTO users(id,email,password_hash,salt,role,name,created_at) VALUES (?,?,?,?,?,?,?)",
            (uid, email, password_hash, salt, role, name, now()),
        )
        c.commit()
        return get_user(uid)


def get_user(uid):
    with _lock:
        row = _connect().execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        return dict(row) if row else None


def get_user_by_email(email):
    with _lock:
        row = _connect().execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
        return dict(row) if row else None


def list_users_by_role(role):
    with _lock:
        rows = _connect().execute("SELECT * FROM users WHERE role=?", (role,)).fetchall()
        return [dict(r) for r in rows]


# Orders
def create_order(customer_id, restaurant_id, total, items, rlat, rlng, clat, clng, idem_key):
    with _lock:
        c = _connect()
        oid = new_id("order")
        c.execute(
            """INSERT INTO orders(id,customer_id,restaurant_id,rider_id,status,payment_status,
            total,items_json,restaurant_lat,restaurant_lng,customer_lat,customer_lng,
            idempotency_key,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (oid, customer_id, restaurant_id, None, "PLACED", "pending", total,
             json.dumps(items), rlat, rlng, clat, clng, idem_key, now(), now()),
        )
        c.commit()
        return get_order(oid)


def get_order(oid):
    with _lock:
        row = _connect().execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        return dict(row) if row else None


def get_order_by_idempotency(key, customer_id):
    if not key:
        return None
    with _lock:
        row = _connect().execute(
            "SELECT * FROM orders WHERE idempotency_key=? AND customer_id=?", (key, customer_id)
        ).fetchone()
        return dict(row) if row else None


def update_order(oid, **fields):
    with _lock:
        c = _connect()
        fields["updated_at"] = now()
        sets = ", ".join(f"{k}=?" for k in fields)
        c.execute(f"UPDATE orders SET {sets} WHERE id=?", (*fields.values(), oid))
        c.commit()
        return get_order(oid)


def list_orders(status=None, limit=100):
    with _lock:
        if status:
            rows = _connect().execute(
                "SELECT * FROM orders WHERE status=? ORDER BY created_at DESC LIMIT ?", (status, limit)
            ).fetchall()
        else:
            rows = _connect().execute(
                "SELECT * FROM orders ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]


def get_rider_active_orders(rider_id):
    with _lock:
        rows = _connect().execute(
            "SELECT * FROM orders WHERE rider_id=? AND status IN ('READY','PICKED_UP')", (rider_id,)
        ).fetchall()
        return [dict(r) for r in rows]


def count_active_assignments(rider_id):
    """Orders currently assigned to this rider and not yet delivered/cancelled."""
    with _lock:
        row = _connect().execute(
            "SELECT COUNT(*) AS n FROM orders WHERE rider_id=? AND status IN ('READY','PICKED_UP')",
            (rider_id,),
        ).fetchone()
        return row["n"]


# Offers
def create_offer(order_id, rider_id, expires_at):
    with _lock:
        c = _connect()
        oid = new_id("offer")
        c.execute(
            "INSERT INTO offers(id,order_id,rider_id,status,expires_at,created_at) VALUES (?,?,?,?,?,?)",
            (oid, order_id, rider_id, "pending", expires_at, now()),
        )
        c.commit()
        return get_offer(oid)


def get_offer(oid):
    with _lock:
        row = _connect().execute("SELECT * FROM offers WHERE id=?", (oid,)).fetchone()
        return dict(row) if row else None


def get_pending_offer(order_id, rider_id):
    with _lock:
        row = _connect().execute(
            "SELECT * FROM offers WHERE order_id=? AND rider_id=? AND status='pending'",
            (order_id, rider_id),
        ).fetchone()
        return dict(row) if row else None


def get_offers_for_rider(rider_id):
    with _lock:
        rows = _connect().execute(
            "SELECT * FROM offers WHERE rider_id=? AND status='pending' ORDER BY created_at DESC",
            (rider_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_pending_offers_for_order(order_id):
    with _lock:
        rows = _connect().execute(
            "SELECT * FROM offers WHERE order_id=? AND status='pending'", (order_id,)
        ).fetchall()
        return [dict(r) for r in rows]


def update_offer(oid, **fields):
    with _lock:
        c = _connect()
        sets = ", ".join(f"{k}=?" for k in fields)
        c.execute(f"UPDATE offers SET {sets} WHERE id=?", (*fields.values(), oid))
        c.commit()
        return get_offer(oid)


def expire_offers(now_ts):
    """Mark pending offers past expiry as expired. Returns the expired rows."""
    with _lock:
        c = _connect()
        rows = c.execute(
            "SELECT * FROM offers WHERE status='pending' AND expires_at<=?", (now_ts,)
        ).fetchall()
        c.execute("UPDATE offers SET status='expired' WHERE status='pending' AND expires_at<=?", (now_ts,))
        c.commit()
        return [dict(r) for r in rows]


def rider_has_pending_offer(order_id, rider_id):
    return get_pending_offer(order_id, rider_id) is not None


def count_pending_offers(rider_id):
    """Pending offers reserve capacity, otherwise one rider could be
    offered far more orders than they can carry."""
    with _lock:
        row = _connect().execute(
            "SELECT COUNT(*) AS n FROM offers WHERE rider_id=? AND status='pending'", (rider_id,)
        ).fetchone()
        return row["n"]


# Locations history
def save_location(rider_id, lat, lng):
    with _lock:
        c = _connect()
        c.execute(
            "INSERT INTO rider_locations(rider_id,lat,lng,created_at) VALUES (?,?,?,?)",
            (rider_id, lat, lng, now()),
        )
        c.commit()


# Webhook events
def webhook_seen(webhook_id):
    with _lock:
        row = _connect().execute("SELECT * FROM webhook_events WHERE id=?", (webhook_id,)).fetchone()
        return dict(row) if row else None


def save_webhook(webhook_id, wtype, order_id, amount):
    with _lock:
        c = _connect()
        c.execute(
            "INSERT OR IGNORE INTO webhook_events(id,type,order_id,amount,processed_at) VALUES (?,?,?,?,?)",
            (webhook_id, wtype, order_id, amount, now()),
        )
        c.commit()


def reset_db():
    """Used only by tests. Drops all rows."""
    with _lock:
        c = _connect()
        for t in ("users", "orders", "offers", "rider_locations", "webhook_events"):
            c.execute(f"DELETE FROM {t}")
        c.commit()
