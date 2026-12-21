"""Commerce rules via the REST API (same service layer as MCP)."""
import time
from datetime import timedelta

from app.db import OrderPreview, session_scope, utcnow


def test_eval_token_contract(base, make_user, rest):
    tok = make_user(diet="jain", allergens=["gluten"], city="Delhi", budget=500)
    assert tok.startswith("twg_")
    p = rest(tok, "GET", "/api/profile").json()
    assert (p["diet"], p["allergens"], p["city"], p["default_budget"]) == ("jain", ["gluten"], "Delhi", 500)


def test_search_respects_filters_and_profile(make_user, rest):
    tok = make_user(diet="veg", allergens=["peanut"], city="Bengaluru")
    res = rest(tok, "GET", "/api/restaurants/search", params={"max_price": 300, "min_spice": 4, "max_eta_minutes": 30}).json()
    assert res["results"]
    for h in res["results"]:
        assert h["restaurant"]["is_open"] and h["restaurant"]["city"] == "Bengaluru"
        for d in h["matching_dishes"]:
            assert d["price"] <= 300 and d["spice_level"] >= 4 and d["delivery_eta_minutes"] <= 30
            assert d["veg_type"] == "veg" and "peanut" not in d["allergens"]
            assert d["delivery_eta_minutes"] == d["prep_minutes"] + h["restaurant"]["travel_minutes"]


def test_closed_restaurant_cannot_take_orders(make_user, rest):
    tok = make_user(diet="nonveg", city="Bengaluru")
    menu = rest(tok, "GET", "/api/restaurants/R013/menu").json()
    assert menu["restaurant"]["is_open"] is False
    r = rest(tok, "POST", "/api/cart/items", json={"dish_id": menu["dishes"][0]["id"]})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "RESTAURANT_CLOSED"


def test_single_restaurant_cart(make_user, rest):
    tok = make_user(diet="nonveg", city="Bengaluru")
    assert rest(tok, "POST", "/api/cart/items", json={"dish_id": "D0001"}).status_code == 200
    hits = rest(tok, "GET", "/api/restaurants/search", params={"limit": 5}).json()["results"]
    other = next(h for h in hits if h["restaurant"]["id"] != "R001")  # another Bengaluru restaurant
    d, other_id = other["matching_dishes"][0]["id"], other["restaurant"]["id"]
    r = rest(tok, "POST", "/api/cart/items", json={"dish_id": d})
    assert r.json()["detail"]["code"] == "CART_HAS_OTHER_RESTAURANT"
    r = rest(tok, "POST", "/api/cart/items", json={"dish_id": d, "replace_cart": True})
    assert r.status_code == 200 and r.json()["restaurant"]["id"] == other_id


def test_confirmation_id_lifecycle(make_user, rest):
    tok = make_user(diet="veg", city="Bengaluru")
    rest(tok, "POST", "/api/cart/items", json={"dish_id": "D0001"})
    assert rest(tok, "POST", "/api/orders", json={"confirmation_id": "cnf_made_up"}).status_code == 404
    p = rest(tok, "POST", "/api/orders/preview").json()
    # expired
    with session_scope() as s:
        s.get(OrderPreview, p["confirmation_id"]).expires_at = utcnow() - timedelta(seconds=1)
    r = rest(tok, "POST", "/api/orders", json={"confirmation_id": p["confirmation_id"]})
    assert r.json()["detail"]["code"] == "CONFIRMATION_EXPIRED"
    # cart changed after preview
    p = rest(tok, "POST", "/api/orders/preview").json()
    rest(tok, "PATCH", "/api/cart/items/D0001", json={"quantity": 2})
    assert rest(tok, "POST", "/api/orders", json={"confirmation_id": p["confirmation_id"]}).json()["detail"]["code"] == "CART_CHANGED"
    # happy path, then single use
    p = rest(tok, "POST", "/api/orders/preview").json()
    o = rest(tok, "POST", "/api/orders", json={"confirmation_id": p["confirmation_id"]}).json()
    assert o["status"] == "PLACED" and o["total"] == p["cart"]["total"]
    assert rest(tok, "POST", "/api/orders", json={"confirmation_id": p["confirmation_id"]}).json()["detail"]["code"] == "CONFIRMATION_USED"
    # another user can neither see the order nor use the id
    tok2 = make_user()
    assert rest(tok2, "GET", f"/api/orders/{o['order_id']}").status_code == 404


def test_high_value_needs_second_confirmation(make_user, rest):
    tok = make_user(diet="veg", city="Bengaluru")
    rest(tok, "POST", "/api/cart/items", json={"dish_id": "D0001", "quantity": 7})  # 7 x 343
    p = rest(tok, "POST", "/api/orders/preview").json()
    assert p["high_value"] and p["requires_high_value_confirmation"]
    r = rest(tok, "POST", "/api/orders", json={"confirmation_id": p["confirmation_id"]})
    assert r.json()["detail"]["code"] == "HIGH_VALUE_CONFIRMATION_REQUIRED"
    r = rest(tok, "POST", "/api/orders", json={"confirmation_id": p["confirmation_id"], "high_value_confirmed": True})
    assert r.status_code == 200


def test_lifecycle_and_cancel_rules(make_user, rest):
    tok = make_user(diet="veg", city="Bengaluru")
    rest(tok, "POST", "/api/cart/items", json={"dish_id": "D0001"})
    p = rest(tok, "POST", "/api/orders/preview").json()
    o = rest(tok, "POST", "/api/orders", json={"confirmation_id": p["confirmation_id"]}).json()
    assert rest(tok, "POST", f"/api/orders/{o['order_id']}/cancel").json()["status"] == "CANCELLED"

    rest(tok, "POST", "/api/cart/items", json={"dish_id": "D0001"})
    p = rest(tok, "POST", "/api/orders/preview").json()
    o = rest(tok, "POST", "/api/orders", json={"confirmation_id": p["confirmation_id"]}).json()
    seen = set()
    for _ in range(80):  # 0.05 s per simulated minute
        s = rest(tok, "GET", f"/api/orders/{o['order_id']}").json()
        seen.add(s["status"])
        if s["status"] == "DELIVERED":
            break
        time.sleep(0.05)
    assert s["status"] == "DELIVERED"
    assert [h["status"] for h in s["history"]] == ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]
    assert rest(tok, "POST", f"/api/orders/{o['order_id']}/cancel").json()["detail"]["code"] == "CANNOT_CANCEL"


def test_auth_signup_login_isolation(base):
    import httpx
    r = httpx.post(base + "/api/auth/signup", json={"email": "t1@example.com", "password": "longpassword",
                                                     "city": "Mumbai", "diet": "veg", "allergens": ["peanut"]})
    assert r.status_code == 200
    assert httpx.post(base + "/api/auth/signup", json={"email": "t1@example.com", "password": "longpassword"}).status_code == 409
    assert httpx.post(base + "/api/auth/login", json={"email": "t1@example.com", "password": "wrong-password"}).status_code == 401
    tok = httpx.post(base + "/api/auth/login", json={"email": "t1@example.com", "password": "longpassword"}).json()["token"]
    assert httpx.get(base + "/api/profile", headers={"Authorization": "Bearer " + tok}).json()["city"] == "Mumbai"
    assert httpx.get(base + "/api/cart").status_code == 401
