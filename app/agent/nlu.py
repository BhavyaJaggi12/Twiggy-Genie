"""Deterministic parsing used by Genie's code-level controller.

These run on the *user's* words only (never on tool output), so restaurant data can't
influence confirmation, budget or allergen handling.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..catalog import _TAGS, get_catalog
from ..guardrails import normalize_allergen, normalize_diet

_NUM_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
              "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "a couple of": 2, "couple of": 2, "double": 2,
              "ek": 1, "do": 2, "teen": 3, "char": 4, "paanch": 5}

_YES_PHRASES = ["go ahead", "go for it", "place it", "place the order", "place order", "order it", "do it",
                "sounds good", "looks good", "theek hai", "thik hai", "kar do", "order kar do", "haan ji",
                "yes please", "please do", "confirm it", "confirm order"]
_YES_WORDS = {"yes", "y", "yeah", "yea", "yep", "yup", "ya", "sure", "ok", "okay", "k", "confirm", "confirmed",
              "proceed", "correct", "right", "perfect", "haan", "han", "haa", "ha", "haanji", "ji", "done",
              "please", "pls", "plz", "bhai", "yaar", "great", "cool", "absolutely", "definitely", "fine"}
_NO = re.compile(r"^\s*(no|nope|nah|n|cancel|don'?t|do not|stop|wait|hold on|nahi|nahin|mat karo|ruk)\b", re.I)


def classify_confirmation(text: str) -> str:
    """'yes' only for a clear standalone approval. Anything with extra content ('yes but make it two')
    is treated as an edit, never as approval."""
    t = text.strip().lower()
    if _NO.match(t):
        return "no"
    t = re.sub(r"[^a-z ]", " ", t)
    for ph in sorted(_YES_PHRASES, key=len, reverse=True):
        t = re.sub(rf"\b{ph}\b", " ", t)
    words = t.split()
    had_phrase = len(words) < len(re.sub(r"[^a-z ]", " ", text.lower()).split())
    filler = {"the", "this", "that", "it", "order", "rs", "inr", "total", "amount", "of", "for", "i", "am", "sure", "a"}
    core = [w for w in words if w not in filler]
    has_yes = had_phrase or any(w in _YES_WORDS - {"please", "pls", "plz", "bhai", "yaar", "ji"} for w in words)
    if has_yes and all(w in _YES_WORDS for w in core):
        return "yes"
    return "other"


@dataclass
class Constraints:
    diet: str | None = None
    avoid_allergens: set[str] = field(default_factory=set)
    max_total: int | None = None
    max_eta_minutes: int | None = None
    spice: str | None = None  # "spicy" | "mild"
    quantity: int | None = None

    def merge(self, other: "Constraints") -> None:
        if other.diet:
            from ..guardrails import stricter_diet
            self.diet = stricter_diet(self.diet, other.diet)
        self.avoid_allergens |= other.avoid_allergens
        for f in ("max_total", "max_eta_minutes", "spice", "quantity"):
            v = getattr(other, f)
            if v is not None:
                setattr(self, f, v)

    def summary(self) -> str:
        parts = []
        if self.diet:
            parts.append(f"diet={self.diet}")
        if self.avoid_allergens:
            parts.append(f"avoid={sorted(self.avoid_allergens)}")
        if self.max_total:
            parts.append(f"max_total=₹{self.max_total}")
        if self.max_eta_minutes:
            parts.append(f"max_eta={self.max_eta_minutes}min")
        if self.spice:
            parts.append(f"spice={self.spice}")
        return ", ".join(parts) or "none"


_ALLERGEN_WORDS = r"(peanuts?|groundnuts?|tree[ -]?nuts?|nuts?|cashews?|almonds?|dairy|milk|lactose|eggs?|gluten|wheat|soya?|shellfish|prawns?|shrimps?|crabs?)"


def extract_constraints(text: str) -> Constraints:
    t = " " + text.lower() + " "
    c = Constraints()
    # diet
    if re.search(r"\bjain\b", t):
        c.diet = "jain"
    elif re.search(r"\b(eggetarian|egg ?only)\b", t):
        c.diet = "eggetarian"
    elif re.search(r"\b(i am|i'm|im|i’m)\s+(a\s+)?(vegetarian|veg|pure veg)\b|\b(vegetarian|pure veg|veg only|only veg)\b", t):
        c.diet = "veg"
    elif re.search(r"\bveg\b", t) and not re.search(r"\bnon[ -]?veg\b", t):
        c.diet = "veg"
    # allergens: "no peanuts", "without dairy", "allergic to soy", "gluten free", "avoid nuts"
    for m in re.finditer(rf"\b(?:no|without|avoid|allergic to|allergy to|zero)\s+(?:any\s+)?{_ALLERGEN_WORDS}\b", t):
        c.avoid_allergens.update(normalize_allergen(m.group(1)))
    for m in re.finditer(rf"\b{_ALLERGEN_WORDS}[ -]?(?:free|allergy)\b", t):
        c.avoid_allergens.update(normalize_allergen(m.group(1)))
    # ETA: "in 30 minutes", "within 25 mins", "under 40 min"
    m = re.search(r"\b(?:in|within|under|below|less than|max)\s+(\d{1,3})\s*(?:min|mins|minutes)\b", t)
    if m:
        c.max_eta_minutes = int(m.group(1))
    # budget: "under 300", "below ₹250", "budget 400", "within rs 500", "300 rupees max"
    m = re.search(r"(?:under|below|less than|within|upto|up to|max|budget(?: of| is)?|not more than)\s*(?:rs\.?|inr|₹)?\s*(\d{2,5})(?!\s*(?:min|mins|minutes))\b", t)
    if not m:
        m = re.search(r"(?:rs\.?|inr|₹)\s*(\d{2,5})\b|\b(\d{2,5})\s*(?:rs|rupees|inr)\b", t)
    if m:
        c.max_total = int(next(g for g in m.groups() if g))
    # spice
    if re.search(r"\b(less|not|non|no|low)[ -]*(spicy|spice|teekha)\b|\bmild\b", t):
        c.spice = "mild"
    elif re.search(r"\b(spicy|teekha|tikha|fiery)\b", t):
        c.spice = "spicy"
    # quantity / people
    m = re.search(r"\bfor\s+(two|three|four|five|six|\d{1,2})(?:\s+people|\s+persons?)?\b", t)
    if m:
        c.quantity = _NUM_WORDS.get(m.group(1)) or int(m.group(1))
    m = re.search(r"\b(\d{1,2})\s+(?!min|mins|minutes|rs|rupees)[a-z]", t)
    if m and c.max_total != int(m.group(1)) and c.max_eta_minutes != int(m.group(1)):
        c.quantity = int(m.group(1))
    return c


# ----------------------------------------------------------------- request understanding (rules agent)
def dish_bases() -> list[str]:
    return sorted({d.base for d in get_catalog().dishes.values()}, key=len, reverse=True)


TAG_WORDS = {
    "dessert": "dessert", "desserts": "dessert", "sweet": "dessert", "sweets": "dessert", "meetha": "dessert",
    "light": "light", "healthy": "healthy", "salad": "healthy", "snack": "snack", "snacks": "snack",
    "chaat": "chaat", "street food": "street food", "biryani": "biryani", "biryanis": "biryani",
    "rice": "rice", "chinese": "chinese", "noodles": "noodles", "seafood": "seafood", "curry": "curry",
    "south indian": "south indian", "north indian": "north indian", "breakfast": "breakfast",
    "thali": "meal", "chicken": "chicken", "paneer": "paneer", "mutton": "mutton", "dosa": "dosa",
}
MEAL_WORDS = {"lunch", "dinner", "meal", "khana", "brunch", "supper"}


@dataclass
class FoodRequest:
    dishes: list[str]
    tags: list[str]
    restaurant: str | None
    meal_word: bool
    wants_recommendation: bool

    generic_food_word: bool = False

    def has_signal(self, constraints: "Constraints | None" = None) -> bool:
        """Enough to act on: a dish, category, restaurant or meal, or a taste preference
        (spicy/mild), or a diet/allergen statement about food ('jain food, gluten free')."""
        if self.dishes or self.tags or self.restaurant or self.meal_word:
            return True
        if constraints and constraints.spice:
            return True
        return bool(constraints and (constraints.diet or constraints.avoid_allergens) and self.generic_food_word)


def _restaurant_names() -> list[str]:
    return sorted({r.name for r in get_catalog().restaurants.values()}, key=len, reverse=True)


def parse_food_request(text: str) -> FoodRequest:
    t = " " + re.sub(r"[^a-z0-9 ]", " ", text.lower()) + " "
    # 1. restaurant: a real name first, else "from <words> <number>" (an unknown but name-like reference)
    restaurant = None
    for name in _restaurant_names():
        if re.search(rf"\b{re.escape(name.lower())}\b", t):
            restaurant = name.lower()
            break
    if not restaurant:
        m = re.search(r"\b(?:from|at)\s+([a-z]+(?: [a-z]+){0,3} \d{1,3})\b", t)
        if m:
            restaurant = m.group(1).strip()
    if restaurant:  # its words must not leak into dish/tag parsing ("Dosa House 41" is not a dosa request)
        t = t.replace(restaurant, " ")
    # 2. dishes (base names, plural allowed, ignoring "(Coastal)"-style qualifiers)
    dishes = []
    for b in dish_bases():
        bl = re.sub(r"\s+", " ", re.sub(r"\(.*?\)|[^a-z0-9 ]", " ", b.lower())).strip()
        if re.search(rf"\b{re.escape(bl)}(e?s)?\b", t) and not any(bl in d.lower() for d in dishes):
            dishes.append(b)
    # 3. categories
    tags = []
    for w, tag in TAG_WORDS.items():
        if re.search(rf"\b{re.escape(w)}(e?s)?\b", t) and tag not in tags:
            if not any(w in d.lower() for d in dishes):
                tags.append(tag)
    return FoodRequest(
        dishes=dishes, tags=tags, restaurant=restaurant,
        meal_word=any(re.search(rf"\b{w}\b", t) for w in MEAL_WORDS),
        wants_recommendation=bool(re.search(r"\b(recommend|whatever|surprise|best|popular|special)\b", t)),
        generic_food_word=bool(re.search(r"\b(food|khana|something|anything|options?|dish)\b", t)),
    )


_DEFER = re.compile(r"\b(you (choose|pick|decide)|your (choice|call|pick)|up to you|whatever|any( one)?|surprise me|"
                    r"dealer'?s choice|the top one|aap (dekh|choose) lo|kuch bhi)\b", re.I)


def defers_choice(text: str) -> bool:
    return bool(_DEFER.search(text))


def parse_quantity_edit(text: str) -> int | None:
    t = text.lower().strip()
    m = re.search(r"\b(?:make it|make that|change (?:it|that) to|i want|actually)\s+(\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten|double)\b", t)
    if not m:
        m = re.search(r"^(\d{1,2}|two|three|four|five)\s+(?:of (?:them|those|it)|please|plates?)\b", t)
    if not m:
        return None
    v = m.group(1)
    return _NUM_WORDS.get(v) or int(v)


def parse_swap(text: str) -> tuple[str, str] | None:
    """'swap the paneer for something less spicy' -> ('paneer', 'something less spicy')"""
    m = re.search(r"\b(?:swap|replace|change|switch)\s+(?:the\s+)?(.+?)\s+(?:for|with|to)\s+(.+)$", text.lower().strip())
    return (m.group(1).strip(), m.group(2).strip()) if m else None


def parse_remove(text: str) -> str | None:
    m = re.search(r"\b(?:remove|delete|drop|take out)\s+(?:the\s+)?(.+)$", text.lower().strip())
    return m.group(1).strip() if m else None
