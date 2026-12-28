"""Does a lot fit the mailer you ship in? Pure, apart from reading the size.

The user's call (2026-10-28): nothing gets shipped that can't go in their
14.5 x 20 in poly mailer - clothing, shoes and jackets included. The size
is a setting ("mailer_size", "14.5x20") they can change; a lot that won't
fit is never a gold mine.

Listings rarely give a full size, so the test goes from surest to roughest:
soft and flat goods always fit; a dimensions line is measured against the
mailer; a hard-to-ship lot doesn't; anything else fits if it weighs about
3 lb or less (a heavier parcel item doesn't go in a poly mailer).
"""

from __future__ import annotations

import re

from . import hibid, metal, weight

DEFAULT_SIZE = (14.5, 20.0)
SETTINGS_KEY = "mailer_size"
# Heaviest item, with no size to go on, that still goes in a mailer.
LIGHT_ENOUGH_LB = 3.0

# Soft or flat: folds, rolls or lies flat in a poly mailer whatever its
# printed size. Clothing and shoes by the user's say-so.
# Not a bare "top": a golf cart "Sun Top" is a 7 ft roof (2026-11-25).
_ALWAYS_FITS_RE = re.compile(
    r"\b(?:shirts?|t-shirt|tee|jersey|blouse|tank top|crop top|sweaters?|cardigan|hoodies?|"
    r"sweatshirt|jackets?|coats?|vest|dress(?:es)?|gowns?|skirts?|jeans|pants|"
    r"shorts|leggings|pajamas|scarf|scarves|hat|cap|beanie|gloves|socks|"
    r"shoes|boots|sneakers|sandals|heels|loafers|slippers|"
    r"necklace|bracelet|bangles?|earrings?|ring|brooch|pins?|pinback|charm|pendant|thimble|"
    r"jewelry|watch|coins?|tokens?|medals?|patch(?:es)?|stamps?|postcards?|"
    r"(?:trading |baseball |football |sports )?cards?|comics?|magazines?|"
    r"\bcds?\b|\bdvds?\b|blu-?ray|vhs|vinyl|\blps?\b|record|"
    r"wallet|keychain|bag charm|purse|clutch|tote|scarf|tie|necktie|belt|"
    # Fabric bags fold flat, whatever size they open to.
    r"bags?|backpack|duffel)\b",
    re.IGNORECASE)
# Never in a mailer, even when a soft-goods word is in the title: a frame
# and glass don't fold, and a "record player", "belt sander", "hat rack" or
# "shoe organizer" isn't the clothing or vinyl its words suggest.
_NEVER_FITS_RE = re.compile(
    r"\b(?:framed|record player|turntable|jukebox|sander|"
    # A golf bag doesn't fold: a rigid tube with legs.
    r"golf (?:club |stand |cart )?bags?|"
    # A hitch, roof or bike rack names what a bag fits, not a rack.
    r"(?<!hitch )(?<!roof )(?<!bike )racks?|organizers?|"
    r"cabinet|shelf|shelves|stand)\b", re.IGNORECASE)


def parse_size(text: str | None) -> tuple[float, float] | None:
    """"14.5x20", "14.5 x 20", "20 by 14.5" -> (14.5, 20.0), narrow side first."""
    nums = re.findall(r"\d+(?:\.\d+)?", text or "")
    if len(nums) != 2:
        return None
    a, b = sorted(float(n) for n in nums)
    return (a, b) if 2 <= a <= 60 and 2 <= b <= 60 else None


def current_size() -> tuple[float, float]:
    from . import settings
    try:
        return parse_size(settings.get(SETTINGS_KEY)) or DEFAULT_SIZE
    except Exception:  # noqa: BLE001 - settings table missing on first boot
        return DEFAULT_SIZE


def size_label(size: tuple[float, float]) -> str:
    return f"{size[0]:g} x {size[1]:g} in"


def _fits_measured(sides: list[float], size: tuple[float, float]) -> bool:
    """A flat mailer bulges around what's in it: an item of length a, width b
    and thickness c needs a + c along the long side and b + c across."""
    a, b, c = (sorted(sides, reverse=True) + [1.0, 1.0])[:3]
    width, length = size
    return a + c <= length and b + c <= width


# A size in feet in the title: "16 ft x 32 ft", "12x24 Foot", "10' x 12'".
_TITLE_FEET_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(?:ft|feet|foot|')?\s*[x×]\s*(\d+(?:\.\d+)?)\s*(?:ft\b|feet\b|foot\b|')",
    re.IGNORECASE)
# Square feet past which a flat item - a pool cover, tarp or rug - is too
# much to fold into a mailer: a 16 x 32 ft solar cover is 512 and ~15 lb
# (A2Z, 2026-11-25, whose cut-off title never said "cover"); a light
# 8 x 10 ft tarp, at 80, still goes.
FOLD_LIMIT_SQFT = 100


def _title_sqft(title: str) -> float | None:
    m = _TITLE_FEET_RE.search(title or "")
    return float(m.group(1)) * float(m.group(2)) if m else None


# A size in inches in the title: "85 Inch", "85-inch", '65"', "24in",
# fractions included ("6-3/8"").
_TITLE_INCHES_RE = re.compile(
    r"(?<![\d/.])((?:\d+[- ])?\d+/\d+|\d+(?:\.\d+)?)\s*-?\s*(?:\"|”|''|in\b|inch(?:es)?\b)",
    re.IGNORECASE)


def _title_longest_inches(title: str) -> float | None:
    """The longest inch measurement a title states, or None. An "85 Inch"
    golf cart sun top - a 7 ft rigid roof - read as a 5 lb mailer item and
    stayed a gold mine (A2Z, 2026-11-25)."""
    sides = [hibid._inches(m.group(1).replace(" ", "-"))
             for m in _TITLE_INCHES_RE.finditer(title or "")]
    return max(sides) if sides else None


def _sure(title: str | None, description: str | None, logistics_ease: str | None,
          size: tuple[float, float]) -> bool | None:
    """Fits or not from the listing's own words and size, or None when only
    the item's weight can decide."""
    t = title or ""
    if _NEVER_FITS_RE.search(t):
        return False
    sqft = _title_sqft(t)
    if sqft is not None and sqft >= FOLD_LIMIT_SQFT:
        return False
    if _ALWAYS_FITS_RE.search(t) or metal.small_piece_grams(t, description):
        return True
    # After the soft goods: a 36" necklace or a 40" belt coils into a mailer;
    # an 85" sun top or a 65" TV doesn't.
    longest = _title_longest_inches(t)
    if longest is not None and longest > size[1]:
        return False
    sides = hibid.dimensions_inches(description)
    # "14" H x 6.5" Diameter": round, so the diameter is the width AND the
    # thickness - not a 1-inch-thick disc.
    if len(sides) == 2 and re.search(r"\bdiam", hibid.dimensions_line(description), re.I):
        sides.append(min(sides))
    if len(sides) >= 2:
        return _fits_measured(sides, size)
    if len(sides) == 1 and sides[0] > size[1]:
        return False                      # one side longer than the mailer
    if (logistics_ease or "").upper() == "HARD":
        return False
    return None


def fits(title: str | None, description: str | None, logistics_ease: str | None,
         weight_lb: float | None, size: tuple[float, float] | None = None) -> bool:
    sure = _sure(title, description, logistics_ease, size or current_size())
    if sure is not None:
        return sure
    return weight_lb is not None and float(weight_lb) <= LIGHT_ENOUGH_LB


# Pricing a lot that can never be a gold mine is money spent on nothing:
# a comp lookup, often an AI check (the user's call, 2026-11-10: "so that I
# don't waste resources analyzing furniture"). Same switches as the grader's
# (services/gold_rules): a rule switched off skips nothing.


def wont_be_gold(title: str | None, description: str | None, logistics_ease: str | None,
                 size: tuple[float, float] | None = None) -> str | None:
    """Why a lot is SURE to fail the mailer or weight rule before it is
    priced, or None. Sure means the listing says so - its words, its size,
    its ship tier, or a recognised item type's weight. An unrecognised title
    is not sure: an AI look might find it small, so it still gets priced."""
    from . import gold_rules
    rules = gold_rules.current()
    size = size or current_size()
    lb = (weight.estimate(title, None, metal.small_piece_grams(title, description))
          or weight.by_item_type(title))
    if rules["weight"] and lb is not None and lb > rules["max_weight_lb"]:
        return f"about {lb:g} lb - over your {rules['max_weight_lb']:g} lb limit"
    if not rules["mailer"]:
        return None
    sure = _sure(title, description, logistics_ease, size)
    if sure is False or (sure is None and lb is not None and lb > LIGHT_ENOUGH_LB):
        return f"won't fit your {size_label(size)} mailer"
    return None
