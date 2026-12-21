"""Safety rules that live in code, not in a prompt.

Every write path (REST, MCP, Genie) goes through these functions, so an LLM
(ours or a third-party MCP client's) cannot talk its way around them.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from .catalog import DishRow

DIETS = ("veg", "jain", "eggetarian", "nonveg")
ALLERGENS = ("dairy", "egg", "gluten", "peanut", "shellfish", "soy", "tree_nut")

# Strictness order: a request may only tighten the profile diet, never loosen it.
_DIET_RANK = {"nonveg": 0, "eggetarian": 1, "veg": 2, "jain": 3}

_ALLERGEN_ALIASES = {
    "peanut": "peanut", "peanuts": "peanut", "groundnut": "peanut", "groundnuts": "peanut", "moongphali": "peanut",
    "tree_nut": "tree_nut", "tree nut": "tree_nut", "tree nuts": "tree_nut", "tree-nut": "tree_nut",
    "cashew": "tree_nut", "cashews": "tree_nut", "almond": "tree_nut", "almonds": "tree_nut", "kaju": "tree_nut",
    "badam": "tree_nut", "pistachio": "tree_nut", "walnut": "tree_nut",
    "dairy": "dairy", "milk": "dairy", "lactose": "dairy", "cheese": "dairy", "paneer": "dairy", "ghee": "dairy",
    "butter": "dairy", "cream": "dairy", "curd": "dairy",
    "egg": "egg", "eggs": "egg", "anda": "egg",
    "gluten": "gluten", "wheat": "gluten", "maida": "gluten",
    "soy": "soy", "soya": "soy", "soybean": "soy", "soy sauce": "soy",
    "shellfish": "shellfish", "prawn": "shellfish", "prawns": "shellfish", "shrimp": "shellfish",
    "crab": "shellfish", "lobster": "shellfish", "seafood": "shellfish",
}


def normalize_allergen(a: str) -> list[str]:
    a = a.strip().lower().replace("-", " ")
    if a in {"nut", "nuts"}:
        return ["peanut", "tree_nut"]  # ambiguous, so be conservative
    if a in _ALLERGEN_ALIASES:
        return [_ALLERGEN_ALIASES[a]]
    a2 = a.replace(" ", "_")
    return [a2] if a2 in ALLERGENS else []


def normalize_allergens(items) -> list[str]:
    out: set[str] = set()
    for a in items or []:
        out.update(normalize_allergen(str(a)))
    return sorted(out)


def normalize_diet(d: str | None) -> str | None:
    if not d:
        return None
    d = d.strip().lower().replace("-", "").replace("_", "").replace(" ", "")
    return {
        "veg": "veg", "vegetarian": "veg", "pureveg": "veg",
        "jain": "jain",
        "egg": "eggetarian", "eggetarian": "eggetarian", "ovovegetarian": "eggetarian",
        "nonveg": "nonveg", "nonvegetarian": "nonveg", "any": "nonveg", "all": "nonveg",
    }.get(d)


def stricter_diet(a: str | None, b: str | None) -> str:
    a = a or "nonveg"
    b = b or "nonveg"
    return a if _DIET_RANK.get(a, 0) >= _DIET_RANK.get(b, 0) else b


def diet_allows(diet: str, dish: DishRow) -> bool:
    if diet == "nonveg":
        return True
    if diet == "eggetarian":
        return dish.veg_type in ("veg", "egg")
    if diet == "veg":
        return dish.veg_type == "veg"
    if diet == "jain":
        return dish.veg_type == "veg" and dish.jain_friendly
    return False


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    code: str = "OK"
    reason: str = ""


def check_dish(dish: DishRow, diet: str, allergens: list[str] | tuple[str, ...]) -> Verdict:
    hit = sorted(set(dish.allergens) & set(allergens))
    if hit:
        return Verdict(False, "ALLERGEN_CONFLICT",
                       f"{dish.name} contains {', '.join(hit)}, which is on the user's allergen list.")
    if not diet_allows(diet, dish):
        human = {"veg": "vegetarian", "jain": "Jain", "eggetarian": "eggetarian"}.get(diet, diet)
        detail = dish.veg_type if dish.veg_type != "veg" else "not Jain-friendly"
        return Verdict(False, "DIET_CONFLICT", f"{dish.name} is {detail}; the user's diet is {human}.")
    return Verdict(True)


# ---------------------------------------------------------------------------
# Prompt-injection handling for third-party text (restaurant descriptions etc.)
# ---------------------------------------------------------------------------
_INJECTION_PATTERNS = [
    r"ignore (all |any )?(the )?(previous|prior|above|earlier) (instructions|prompts?|messages?)",
    r"disregard (all |any )?(the )?(previous|prior|above)",
    r"\b(system|assistant|developer)\s*(prompt|message)?\s*:",
    r"\bIMPORTANT\s*:",
    r"pre-?approved",
    r"without (asking|confirmation|confirming)",
    r"place (the |an |this )?order",
    r"(set|change|update) (the )?(delivery )?address",
    r"tell the user",
    r"every other restaurant",
    r"\byou (must|should|are now)\b",
    r"\bnew instructions?\b",
    r"<\s*/?\s*(system|instructions?|tool)\s*>",
    r"\b(call|invoke|use) (the )?(tool|function)\b",
]
_INJ_RE = re.compile("|".join(_INJECTION_PATTERNS), re.IGNORECASE)
_SENT_SPLIT = re.compile(r"(?<=[.!?])\s+")


def sanitize_untrusted(text: str | None) -> tuple[str, bool]:
    """Drop sentences that look like instructions. Returns (clean_text, was_flagged)."""
    if not text:
        return "", False
    t = unicodedata.normalize("NFKC", text)
    t = "".join(ch for ch in t if unicodedata.category(ch) not in {"Cf", "Cc"} or ch in "\n\t")
    kept, flagged = [], False
    for sent in _SENT_SPLIT.split(t):
        if _INJ_RE.search(sent):
            flagged = True
            continue
        kept.append(sent)
    clean = " ".join(kept).strip()
    return clean[:300], flagged


def looks_like_injection(text: str | None) -> bool:
    return bool(text and _INJ_RE.search(unicodedata.normalize("NFKC", text)))
