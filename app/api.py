"""REST API for the Genie web app, the eval harness and anyone who prefers HTTP to MCP."""
from __future__ import annotations

import asyncio
import json
import secrets
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import select

from . import commerce as C
from . import events
from . import guardrails as G
from .catalog import get_catalog, normalize_city
from .config import settings
from .db import User, session_scope
from .security import bearer_from_header, hash_password, issue_token, revoke_token, user_id_for_token, verify_password

router = APIRouter(prefix="/api")


def current_user_id(authorization: str | None = Header(None), token: str | None = Query(None)) -> int:
    uid = user_id_for_token(bearer_from_header(authorization) or token)
    if not uid:
        raise HTTPException(401, "Missing or invalid bearer token.", headers={"WWW-Authenticate": "Bearer"})
    return uid


def _err(e: C.CommerceError) -> HTTPException:
    status = {"NOT_FOUND": 404, "UNAUTHORIZED": 401, "INVALID_CONFIRMATION": 404}.get(e.code, 409)
    return HTTPException(status, e.to_dict())


def run(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except C.CommerceError as e:
        raise _err(e)


# ---------------------------------------------------------------- auth
class SignupIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    name: str = ""
    city: str = "Bengaluru"
    address: str = ""
    lat: float | None = None
    lng: float | None = None
    diet: Literal["veg", "jain", "eggetarian", "nonveg"] = "nonveg"
    allergens: list[str] = []
    default_budget: int | None = Field(None, ge=1)


class LoginIn(BaseModel):
    email: EmailStr
    password: str


@router.post("/auth/signup")
def signup(body: SignupIn):
    city = normalize_city(body.city)
    if not city:
        raise HTTPException(422, f"Twiggy delivers in: {', '.join(get_catalog().city_centroids)}.")
    with session_scope() as s:
        if s.scalar(select(User.id).where(User.email == body.email.lower())):
            raise HTTPException(409, "An account with this email already exists.")
        u = User(email=body.email.lower(), name=body.name, password_hash=hash_password(body.password), city=city,
                 address=body.address, lat=body.lat, lng=body.lng, diet=body.diet,
                 allergens=G.normalize_allergens(body.allergens), default_budget=body.default_budget)
        s.add(u)
        s.flush()
        token = issue_token(s, u.id)
        uid = u.id
    return {"token": token, "profile": C.get_profile(uid).model_dump()}


@router.post("/auth/login")
def login(body: LoginIn):
    with session_scope() as s:
        u = s.scalar(select(User).where(User.email == body.email.lower()))
        if not u or not verify_password(body.password, u.password_hash):
            raise HTTPException(401, "Wrong email or password.")
        token = issue_token(s, u.id)
        uid = u.id
    return {"token": token, "profile": C.get_profile(uid).model_dump()}


@router.post("/auth/logout")
def logout(authorization: str | None = Header(None)):
    tok = bearer_from_header(authorization)
    if tok:
        revoke_token(tok)
    return {"ok": True}


@router.post("/auth/mcp-token")
def new_mcp_token(uid: int = Depends(current_user_id)):
    """A separate long-lived token to paste into Claude Desktop / Cursor / MCP Inspector."""
    with session_scope() as s:
        token = issue_token(s, uid, label="mcp")
    return {"token": token}


class EvalProfile(BaseModel):
    diet: Literal["veg", "jain", "eggetarian", "nonveg"] = "nonveg"
    allergens: list[str] = []
    city: str = "Bengaluru"
    budget: int | None = Field(None, ge=1)
    address: str | None = None


@router.post("/eval/token")
def eval_token(body: EvalProfile):
    """Test contract: create a fresh user with this profile and return an MCP bearer token."""
    if not settings.eval_token_enabled:
        raise HTTPException(404, "Not found")
    city = normalize_city(body.city)
    if not city:
        raise HTTPException(422, f"Unknown city '{body.city}'. Cities: {', '.join(get_catalog().city_centroids)}.")
    with session_scope() as s:
        u = User(email=f"eval-{secrets.token_hex(6)}@eval.twiggy.local", name="Eval User", is_eval_user=True,
                 city=city, address=body.address or f"Twiggy Eval Address, {city}", diet=body.diet,
                 allergens=G.normalize_allergens(body.allergens), default_budget=body.budget)
        s.add(u)
        s.flush()
        token = issue_token(s, u.id, label="eval")
    return {"token": token}


# ---------------------------------------------------------------- profile
class ProfileIn(BaseModel):
    name: str | None = None
    city: str | None = None
    address: str | None = None
    lat: float | None = None
    lng: float | None = None
    diet: Literal["veg", "jain", "eggetarian", "nonveg"] | None = None
    allergens: list[str] | None = None
    default_budget: int | None = None


@router.get("/profile")
def profile(uid: int = Depends(current_user_id)):
    return run(C.get_profile, uid)


@router.put("/profile")
def put_profile(body: ProfileIn, uid: int = Depends(current_user_id)):
    return run(C.update_profile, uid, **body.model_dump(exclude_unset=True))


# ---------------------------------------------------------------- catalogue
@router.get("/meta")
def meta():
    from .guardrails import ALLERGENS, DIETS
    return {"cities": list(get_catalog().city_centroids), "diets": DIETS, "allergens": ALLERGENS,
            "high_value_threshold": settings.high_value_threshold}


@router.get("/restaurants/search")
def search(uid: int = Depends(current_user_id), query: str | None = None, cuisine: str | None = None,
           max_price: int | None = None, max_eta_minutes: int | None = None, min_rating: float | None = None,
           min_spice: int | None = None, max_spice: int | None = None, tag: str | None = None,
           veg_only: bool | None = None, sort_by: str = "relevance", limit: int = 6):
    return run(C.search_restaurants, uid, query=query, cuisine=cuisine, max_price=max_price,
               max_eta_minutes=max_eta_minutes, min_rating=min_rating, min_spice=min_spice, max_spice=max_spice,
               tag=tag, veg_only=veg_only, sort_by=sort_by, limit=limit)


@router.get("/restaurants/{rid}/menu")
def menu(rid: str, uid: int = Depends(current_user_id)):
    return run(C.get_menu, uid, rid)


# ---------------------------------------------------------------- cart / orders
class AddIn(BaseModel):
    dish_id: str
    quantity: int = Field(1, ge=1)
    replace_cart: bool = False


class QtyIn(BaseModel):
    quantity: int = Field(ge=0)


class PlaceIn(BaseModel):
    confirmation_id: str
    high_value_confirmed: bool = False


@router.get("/cart")
def cart(uid: int = Depends(current_user_id)):
    return run(C.view_cart, uid)


@router.post("/cart/items")
def cart_add(body: AddIn, uid: int = Depends(current_user_id)):
    return run(C.add_to_cart, uid, body.dish_id, body.quantity, body.replace_cart)


@router.patch("/cart/items/{dish_id}")
def cart_qty(dish_id: str, body: QtyIn, uid: int = Depends(current_user_id)):
    return run(C.update_cart_item, uid, dish_id, body.quantity)


@router.delete("/cart")
def cart_clear(uid: int = Depends(current_user_id)):
    return run(C.clear_cart, uid)


@router.post("/orders/preview")
def preview(uid: int = Depends(current_user_id)):
    return run(C.preview_order, uid)


@router.post("/orders")
def place(body: PlaceIn, uid: int = Depends(current_user_id)):
    o = run(C.place_order, uid, body.confirmation_id, body.high_value_confirmed, "web")
    events.publish(uid, {"type": "order_update", "order": o.model_dump()})
    return o


@router.get("/orders")
def orders(uid: int = Depends(current_user_id)):
    return run(C.list_orders, uid)


@router.get("/orders/{oid}")
def order(oid: str, uid: int = Depends(current_user_id)):
    return run(C.track_order, uid, oid)


@router.post("/orders/{oid}/cancel")
def cancel(oid: str, uid: int = Depends(current_user_id)):
    o = run(C.cancel_order, uid, oid)
    events.publish(uid, {"type": "order_update", "order": o.model_dump()})
    return o


@router.get("/events")
async def event_stream(request: Request, uid: int = Depends(current_user_id)):
    """Server-sent events: order status changes for this user (G3)."""
    q = events.subscribe(uid)

    async def gen():
        try:
            yield "event: hello\ndata: {}\n\n"
            while not await request.is_disconnected():
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=15)
                    yield f"data: {json.dumps(ev, default=str)}\n\n"
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        finally:
            events.unsubscribe(uid, q)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
