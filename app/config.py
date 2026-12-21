"""Configuration for Tomato Live. All values come from env vars, with safe defaults."""
import os

DATABASE_URL = os.environ.get("DATABASE_URL", "sqlite:///./tomato_live.db")
# Plain file path derived from DATABASE_URL for sqlite3 use.
DB_PATH = DATABASE_URL.replace("sqlite:///", "") if DATABASE_URL.startswith("sqlite:///") else "./tomato_live.db"
JWT_SECRET = os.environ.get("JWT_SECRET", "tomato-live-dev-secret-change-me")
JWT_ALGORITHM = "HS256"
JWT_EXPIRE_MINUTES = int(os.environ.get("JWT_EXPIRE_MINUTES", "1440"))
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "whsec_aiopen_r2_test")
EVAL_MODE = os.environ.get("EVAL_MODE", "").lower() == "true" or os.environ.get("ENABLE_EVAL", "").lower() == "true"
REDIS_URL = os.environ.get("REDIS_URL", "")
RATE_LIMIT_PER_MIN = int(os.environ.get("RATE_LIMIT_PER_MIN", "300"))
# Dispatch tuning, all in seconds / km.
OFFER_TIMEOUT_SECONDS = 30
RIDER_OFFLINE_SECONDS = 60
DISPATCH_RADII_KM = [3.0, 5.0, 10.0]
AVG_SPEED_KMH = 30.0
