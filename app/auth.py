"""JWT auth and roles. Passwords are SHA-256 with a per-user salt."""
import hashlib
import secrets
import time

import jwt
from fastapi import Depends, HTTPException, Request

from . import config, db

ROLES = {"customer", "restaurant", "rider", "admin"}


def hash_password(password, salt):
    return hashlib.sha256((salt + password).encode()).hexdigest()


def make_token(user):
    payload = {
        "sub": user["id"],
        "email": user["email"],
        "role": user["role"],
        "exp": int(time.time()) + config.JWT_EXPIRE_MINUTES * 60,
    }
    return jwt.encode(payload, config.JWT_SECRET, algorithm=config.JWT_ALGORITHM)


def decode_token(token):
    return jwt.decode(token, config.JWT_SECRET, algorithms=[config.JWT_ALGORITHM])


def public_user(user):
    return {"id": user["id"], "email": user["email"], "role": user["role"], "name": user.get("name")}


def get_current_user(request: Request):
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing bearer token")
    token = auth[7:]
    try:
        payload = decode_token(token)
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    user = db.get_user(payload.get("sub", ""))
    if not user:
        raise HTTPException(status_code=401, detail="User not found")
    return user


def optional_user(request: Request):
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None
    try:
        payload = decode_token(auth[7:])
    except Exception:
        return None
    return db.get_user(payload.get("sub", ""))


def require_roles(*roles):
    def checker(user=Depends(get_current_user)):
        if user["role"] not in roles:
            raise HTTPException(status_code=403, detail=f"Role {user['role']} cannot do this, need one of {roles}")
        return user

    return checker


def register_user(email, password, role, name=None):
    if role not in ROLES:
        raise ValueError("Invalid role")
    if db.get_user_by_email(email):
        raise ValueError("Email already registered")
    salt = secrets.token_hex(8)
    return db.create_user(email, hash_password(password, salt), salt, role, name)


def login_user(email, password):
    user = db.get_user_by_email(email)
    if not user or hash_password(password, user["salt"]) != user["password_hash"]:
        return None
    return user
