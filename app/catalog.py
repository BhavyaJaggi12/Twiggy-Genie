"""Seeding plus an in-memory read model of the (static) catalogue.

Restaurants and dishes never change at runtime, so search runs against an
in-memory index built once from the database. Carts and orders always go to the DB.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from functools import lru_cache

from sqlalchemy import select

from .config import settings
from .db import Base, Dish, Restaurant, engine, session_scope

# Tags derived from the base dish name ("Paneer Biryani (Large)" -> "Paneer Biryani").
_TAGS: dict[str, list[str]] = {
    "dessert": ["Chocolate Brownie", "Fruit Custard", "Gulab Jamun", "Peanut Chikki", "Rasmalai"],
    "light": ["Quinoa Salad", "Sprouts Chaat", "Millet Khichdi", "Idli Sambar", "Rava Upma",
              "Paneer Tikka Salad", "Grilled Chicken Bowl", "Lemon Rice", "Jeera Rice", "Medu Vada"],
    "healthy": ["Quinoa Salad", "Sprouts Chaat", "Millet Khichdi", "Paneer Tikka Salad", "Grilled Chicken Bowl"],
    "snack": ["Pani Puri", "Bhel Puri", "Vada Pav", "Dabeli", "Pav Bhaji", "Medu Vada", "Sprouts Chaat",
              "Chicken Kathi Roll"],
    "street food": ["Pani Puri", "Bhel Puri", "Vada Pav", "Dabeli", "Pav Bhaji", "Chicken Kathi Roll"],
    "chaat": ["Pani Puri", "Bhel Puri", "Sprouts Chaat", "Dabeli"],
    "biryani": ["Paneer Biryani", "Veg Dum Biryani", "Hyderabadi Chicken Biryani", "Mutton Biryani", "Egg Biryani"],
    "rice": ["Jeera Rice", "Lemon Rice", "Egg Fried Rice", "Schezwan Fried Rice", "Paneer Biryani",
             "Veg Dum Biryani", "Hyderabadi Chicken Biryani", "Mutton Biryani", "Egg Biryani"],
    "chinese": ["Veg Hakka Noodles", "Veg Manchurian", "Schezwan Fried Rice", "Egg Fried Rice",
                "Kung Pao Chicken", "Chilli Paneer"],
    "noodles": ["Veg Hakka Noodles"],
    "seafood": ["Prawn Curry", "Crab Masala", "Fish Fry"],
    "curry": ["Butter Chicken", "Paneer Butter Masala", "Dal Makhani", "Kadai Paneer", "Rogan Josh",
              "Chettinad Chicken", "Prawn Curry", "Crab Masala"],
    "south indian": ["Masala Dosa", "Mysore Masala Dosa", "Idli Sambar", "Medu Vada", "Rava Upma",
                     "Lemon Rice", "Veg Thali (Coastal)"],
    "north indian": ["Butter Chicken", "Paneer Butter Masala", "Dal Makhani", "Kadai Paneer", "Rogan Josh",
                     "Chole Bhature", "Aloo Paratha", "Jeera Rice"],
    "breakfast": ["Masala Dosa", "Mysore Masala Dosa", "Idli Sambar", "Medu Vada", "Rava Upma", "Aloo Paratha"],
    "meal": ["Veg Thali (Coastal)", "Chole Bhature", "Paneer Biryani", "Veg Dum Biryani",
             "Hyderabadi Chicken Biryani", "Mutton Biryani", "Egg Biryani"],
    "chicken": ["Butter Chicken", "Chettinad Chicken", "Chicken Kathi Roll", "Grilled Chicken Bowl",
                "Hyderabadi Chicken Biryani", "Kung Pao Chicken"],
    "paneer": ["Chilli Paneer", "Kadai Paneer", "Paneer Biryani", "Paneer Butter Masala", "Paneer Tikka Salad"],
    "mutton": ["Mutton Biryani", "Rogan Josh"],
    "dosa": ["Masala Dosa", "Mysore Masala Dosa"],
}

_VARIANT_RE = re.compile(r"\s+\((Combo|Large|Regular|Special)\)$")


def base_name(name: str) -> str:
    return _VARIANT_RE.sub("", name)


def variant_of(name: str) -> str | None:
    m = _VARIANT_RE.search(name)
    return m.group(1) if m else None


def tags_for(name: str) -> list[str]:
    b = base_name(name)
    return sorted(t for t, names in _TAGS.items() if b in names)


@dataclass(frozen=True)
class RestaurantRow:
    id: str
    name: str
    city: str
    cuisine: str
    description: str
    lat: float
    lng: float
    rating: float
    open_hours: str
    is_open: bool
    price_band: int


@dataclass(frozen=True)
class DishRow:
    id: str
    restaurant_id: str
    name: str
    base: str
    variant: str | None
    veg_type: str
    jain_friendly: bool
    spice_level: int
    allergens: tuple[str, ...]
    price: int
    prep_minutes: int
    rating: float
    tags: tuple[str, ...]


@dataclass
class Catalog:
    restaurants: dict[str, RestaurantRow] = field(default_factory=dict)
    dishes: dict[str, DishRow] = field(default_factory=dict)
    dishes_by_restaurant: dict[str, list[DishRow]] = field(default_factory=dict)
    city_centroids: dict[str, tuple[float, float]] = field(default_factory=dict)


def init_db_and_seed() -> None:
    Base.metadata.create_all(engine)
    with session_scope() as s:
        if s.scalar(select(Restaurant.id).limit(1)):
            return
        rs = json.loads((settings.data_dir / "restaurants.json").read_text())
        ds = json.loads((settings.data_dir / "dishes.json").read_text())
        s.add_all(Restaurant(**r) for r in rs)
        s.flush()
        s.add_all(Dish(**d) for d in ds)


DEMO_PASSWORD = "twiggy-demo-123"
DEMO_USERS = [
    # email, name, city, diet, allergens, budget, address
    ("demo.veg@twiggy.dev", "Demo Veg", "Bengaluru", "veg", ["peanut"], 500, "12 Indiranagar 100ft Road, Bengaluru"),
    ("demo.jain@twiggy.dev", "Demo Jain", "Mumbai", "jain", ["gluten"], 400, "7 Marine Drive, Mumbai"),
    ("demo.nonveg@twiggy.dev", "Demo Non-veg", "Chennai", "nonveg", ["shellfish"], 800, "4 Besant Nagar 2nd Ave, Chennai"),
]


def seed_demo_users() -> None:
    """Public demo accounts for reviewers (README → Test logins). Disable with DEMO_USERS_ENABLED=false."""
    import os
    if os.getenv("DEMO_USERS_ENABLED", "true").lower() in {"0", "false", "no"}:
        return
    from .db import User
    from .security import hash_password
    with session_scope() as s:
        for email, name, city, diet, allergens, budget, address in DEMO_USERS:
            if not s.scalar(select(User.id).where(User.email == email)):
                s.add(User(email=email, name=name, city=city, diet=diet, allergens=allergens,
                           default_budget=budget, address=address, password_hash=hash_password(DEMO_PASSWORD)))


@lru_cache(maxsize=1)
def get_catalog() -> Catalog:
    cat = Catalog()
    with session_scope() as s:
        for r in s.scalars(select(Restaurant)):
            cat.restaurants[r.id] = RestaurantRow(
                r.id, r.name, r.city, r.cuisine, r.description, r.lat, r.lng, r.rating,
                r.open_hours, bool(r.is_open), r.price_band,
            )
        for d in s.scalars(select(Dish).order_by(Dish.id)):
            row = DishRow(
                d.id, d.restaurant_id, d.name, base_name(d.name), variant_of(d.name), d.veg_type,
                bool(d.jain_friendly), d.spice_level, tuple(d.allergens or []), d.price,
                d.prep_minutes, d.rating, tuple(tags_for(d.name)),
            )
            cat.dishes[d.id] = row
            cat.dishes_by_restaurant.setdefault(d.restaurant_id, []).append(row)
    by_city: dict[str, list[tuple[float, float]]] = {}
    for r in cat.restaurants.values():
        by_city.setdefault(r.city, []).append((r.lat, r.lng))
    for city, pts in by_city.items():
        cat.city_centroids[city] = (
            round(sum(p[0] for p in pts) / len(pts), 5),
            round(sum(p[1] for p in pts) / len(pts), 5),
        )
    return cat


def normalize_city(city: str | None) -> str | None:
    if not city:
        return None
    c = city.strip().lower()
    aliases = {"bangalore": "bengaluru", "bombay": "mumbai", "new delhi": "delhi", "madras": "chennai",
               "gurgaon": "delhi", "noida": "delhi", "hyd": "hyderabad", "blr": "bengaluru"}
    c = aliases.get(c, c)
    for known in get_catalog().city_centroids:
        if known.lower() == c:
            return known
    return None
