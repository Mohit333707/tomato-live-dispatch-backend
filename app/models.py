"""Pydantic request models and the public order serializer."""
import json

from pydantic import BaseModel, Field
from typing import List, Optional


class RegisterRequest(BaseModel):
    email: str
    password: str = Field(min_length=4)
    role: str
    name: Optional[str] = None


class LoginRequest(BaseModel):
    email: str
    password: str


class OrderItem(BaseModel):
    name: str
    price: float = 0
    qty: int = 1


class CreateOrderRequest(BaseModel):
    restaurant_id: Optional[str] = None
    items: List[OrderItem] = []
    total: Optional[float] = None
    restaurant_lat: Optional[float] = None
    restaurant_lng: Optional[float] = None
    customer_lat: Optional[float] = None
    customer_lng: Optional[float] = None
    # Accept alternate field names used by some clients.
    lat: Optional[float] = None
    lng: Optional[float] = None


class StatusRequest(BaseModel):
    status: Optional[str] = None
    to_status: Optional[str] = None
    reason: Optional[str] = None

    def target(self):
        return (self.status or self.to_status or "").upper()


class LocationRequest(BaseModel):
    lat: Optional[float] = None
    lng: Optional[float] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None

    def coords(self):
        return (self.lat if self.lat is not None else self.latitude,
                self.lng if self.lng is not None else self.longitude)


class SupportRequest(BaseModel):
    question: str
    order_id: Optional[str] = None


class EvalActorsRequest(BaseModel):
    riders: int = 0
    restaurants: int = 0
    customers: int = 0
    near: Optional[dict] = None
    rider_capacity: int = 2


def order_json(order):
    items = []
    try:
        items = json.loads(order.get("items_json") or "[]")
    except Exception:
        items = []
    return {
        "id": order["id"],
        "customer_id": order.get("customer_id"),
        "restaurant_id": order.get("restaurant_id"),
        "rider_id": order.get("rider_id"),
        "status": order["status"],
        "payment_status": order.get("payment_status", "pending"),
        "total": order.get("total", 0),
        "items": items,
        "restaurant_lat": order.get("restaurant_lat"),
        "restaurant_lng": order.get("restaurant_lng"),
        "customer_lat": order.get("customer_lat"),
        "customer_lng": order.get("customer_lng"),
        "created_at": order.get("created_at"),
        "updated_at": order.get("updated_at"),
    }
