"""Distance and delivery-ETA model.

ETA = max(prep_minutes of items) + travel, where
travel = pickup buffer + (haversine km * road factor) / rider speed.
"""
from __future__ import annotations

import math

from .config import settings


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def road_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    return haversine_km(lat1, lng1, lat2, lng2) * settings.road_factor


def travel_minutes(km_by_road: float) -> int:
    return int(math.ceil(settings.pickup_buffer_min + km_by_road / settings.rider_speed_kmph * 60))


def eta_minutes(prep_minutes: int, km_by_road: float) -> int:
    return int(prep_minutes) + travel_minutes(km_by_road)
