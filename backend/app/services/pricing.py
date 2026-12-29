"""Resale-price estimation from marketplace comps.

Ported from the prototype's ebay_prices.py, trimmed to the sanctioned APIs:
  1. SoldComps API (sold listings, 90 days) — used when SOLDCOMPS_API_KEY is set.
  2. eBay Browse API active listings — the fallback price signal.
The prototype's raw eBay HTML scraping tier is deliberately dropped (captcha
arms race), as are its dead integrations (Mercari, GoCollect).

All the anti-garbage filters carry over: relevance filtering (majority of query
tokens must appear in a comp title), quantity-mismatch filtering (single item vs
"lot of 12"), IQR outlier trimming, the variance cap, and the generic-title
single-comp ceiling. Each guard exists because a real lot got mispriced without it.
"""

import logging
import math
import os
import re
import statistics
import threading
import time
from typing import Optional

from datetime import datetime, timedelta, timezone

import httpx

from . import coins, ebay, funko, jewelry

logger = logging.getLogger(__name__)

SOLDCOMPS_API_KEY = os.environ.get("SOLDCOMPS_API_KEY", "")

# --- Retail price printed in the lot title ------------------------------
# Amazon returns/overstock houses lead every title with the item's retail
# price: "$30 Hagerty Flatware Silver Dip", "New $122 Suptek 3-Shelf
# Bracket". On those catalogs it's a far better signal than comps — the
# goods are new, generic, and drown a keyword comp search in noise.
#
# Anchored at the START (after an optional condition word) on purpose. A
# mid-title dollar amount is nearly always something else: "Get $5.00 Store
# Credit", "$1 Starts", a model number, a promo.
_TITLE_RETAIL_RE = re.compile(
    r"""^\s*
        (?:(?:brand\s+new|open\s+box|like\s+new|pre-?owned|refurb(?:ished)?|
              new|opened|sealed|unsealed|used|tested|untested|missing|
              incomplete|damaged|dented|torn|scratched|cracked|stained|
              boxed|nib|nwt|nip)
           [\s\-:|,]*){0,3}
        \$\s?(\d{1,3}(?:,\d{3})+(?:\.\d{2})?|\d{1,4}(?:\.\d{2})?)\b
    """,
    re.IGNORECASE | re.VERBOSE)

# Bid-speak rather than a sticker price: "$1 Starts", "$10 off", "$5 Store
# Credit". Only checked in the short run of text AFTER the amount — scanning
# the whole title rejected "New $35 NEW Compound W Freeze Off Wart Remover"
# on the "Off" in the product name.
_RETAIL_BID_SPEAK = re.compile(
    r"^\W*(?:start(?:s|ing)?|bid|bids|bidding|increment|reserve|minimum|min|"
    r"off|credit|coupon|rebate|discount)\b",
    re.IGNORECASE)

# Face value, not a retail sticker: a $50 gift card resells for about $45,
# not half. Checked across the whole title. Currency itself needs no entry
# here — "1976 $2 Bill" doesn't lead with the price, so the anchor rejects it.
_RETAIL_FACE_VALUE = re.compile(
    r"\b(?:gift\s?card|giftcard|e-?gift|gift\s+certificate|voucher|"
    r"store\s+credit)\b",
    re.IGNORECASE)

# Liquidation goods resell for roughly half their retail sticker.
MSRP_REALIZATION = float(os.environ.get("MSRP_REALIZATION", "0.5"))
# Outside this range the leading number is almost certainly not a price.
_RETAIL_MIN, _RETAIL_MAX = 3.0, 5000.0


def retail_from_title(title: str) -> Optional[float]:
    """The retail price a liquidation house stamped on the front of a title.

    Returns None when the title has no leading price, when the number is
    implausible as retail, or when the dollar figure is a face value rather
    than a sticker price.
    """
    if not title:
        return None
    m = _TITLE_RETAIL_RE.match(title)
    if not m:
        return None
    if _RETAIL_FACE_VALUE.search(title):
        return None
    if _RETAIL_BID_SPEAK.match(title[m.end():m.end() + 24]):
        return None
    try:
        value = float(m.group(1).replace(",", ""))   # "$1,200"
    except ValueError:
        return None
    return value if _RETAIL_MIN <= value <= _RETAIL_MAX else None


# The house's own retail estimate, printed in the description: "Estimated
# Retail Value: Approximately $15 to $25", "Estimated Retail Price: $40.00 -
# $50.00 USD", "Estimated retail value ranges from $25 to $50". A keyword comp
# search on a generic title finds the name-brand version of the item - plastic
# shelving priced off metal racks, a no-name DVD player off Sony (#660 audit) -
# so the house's figure for the thing actually in the lot caps the resale.
_DESC_PRICE = r"\$\s?(\d{1,3}(?:,\d{3})+(?:\.\d{2})?|\d{1,4}(?:\.\d{2})?)"
_DESC_RETAIL_RE = re.compile(
    r"estimated\s+retail\s+(?:price|value)\b[^$\d]{0,40}" + _DESC_PRICE
    + r"(?:\s*(?:usd\s*)?(?:-|–|—|to)\s*" + _DESC_PRICE.replace(r"\$\s?", r"\$?\s?") + ")?",
    re.IGNORECASE)


def retail_from_description(description: Optional[str]) -> Optional[float]:
    """The bottom of the house's printed retail estimate, or None.

    A range gives its low end ("$20 to $40" -> 20): that is what you can
    count on getting for it, so it's what the lot is graded on.
    """
    m = _DESC_RETAIL_RE.search(description or "")
    if not m:
        return None
    try:
        value = float(m.group(1).replace(",", ""))
    except ValueError:
        return None
    return value if _RETAIL_MIN <= value <= _RETAIL_MAX else None


# A size, count or decade, not a model: "4-tier", "50ft", "2pk", "1950s".
_NOT_A_MODEL_RE = re.compile(
    r"^\d+-?(?:s|ft|in|inch|oz|lbs?|pcs?|pk|pack|piece|tier|qt|gal|mm|cm|ml|l|v|w|"
    r"mah|gb|tb|x|way|cup|quart|watt|volt|amp|ct|count)$")


def comps_name_the_model(title: Optional[str], comps) -> bool:
    """True when the lot's title names a model code and at least half its
    comps name the same one - the comps are the item, not a lookalike.

    Then they outrank the house's printed estimate: a Coleman 220J sold at
    $40-50 again and again, whatever "$25 to $50" the house wrote. Generic
    lots (shelving, a frame drum) name no model, so they stay capped.
    """
    name = title_without_retail_prefix(title or "")
    codes = {c for c in _model_codes(name) if not _NOT_A_MODEL_RE.match(c)}
    # Part numbers can be all digits (Greenlee 35713). Five or more, so a
    # year ("1985") never counts as one.
    codes |= set(re.findall(r"(?<![\d.$])\d{5,}(?![\d.])", name))
    if not codes:
        return False
    titles = [str(c.get("title") or "").lower() for c in (comps or [])
              if isinstance(c, dict) and c.get("title")]
    if len(titles) < 2:
        return False
    hits = sum(1 for t in titles if any(code in t for code in codes))
    return hits * 2 >= len(titles)


# Condition words the liquidation houses stamp ahead of the price, mapped to
# the same verdict vocabulary the AI pass uses. Reading them off the title is
# free, so a lot whose price is already printed needs no model call at all.
_TITLE_CONDITION = [
    (re.compile(r"\b(?:missing|incomplete|damaged|dented|torn|cracked|"
                r"for\s+parts)\b", re.IGNORECASE), "broken, damaged, or for parts"),
    (re.compile(r"\b(?:sealed|brand\s+new|nib|nwt|nip)\b", re.IGNORECASE),
     "mint condition or working perfectly"),
    (re.compile(r"\b(?:opened|open\s+box|used|pre-?owned|refurb(?:ished)?|"
                r"like\s+new|stained|scratched|tested)\b", re.IGNORECASE),
     "normal wear and tear"),
]


def condition_from_title(title: str) -> str:
    """Condition verdict from the words a liquidation house puts up front.

    Only the prefix is read — the words that appear before the price are the
    house's condition grade, whereas the same word later in the string is
    usually part of the product ("Compound W Freeze Off", "New York Yankees").

    Defaults to normal wear: overstock is mostly unused, and the resale
    figure is already halved, so a second haircut would double-discount.
    """
    m = _TITLE_RETAIL_RE.match(title or "")
    prefix = (title or "")[:m.start(1)] if m else (title or "")[:24]
    for pattern, verdict in _TITLE_CONDITION:
        if pattern.search(prefix):
            return verdict
    return "normal wear and tear"


def title_without_retail_prefix(title: str) -> str:
    """The product name with the house's price and condition stamp removed —
    what you'd actually type into a search box."""
    m = _TITLE_RETAIL_RE.match(title or "")
    if not m:
        return (title or "").strip()
    rest = (title or "")[m.end():].lstrip(" -:|,").strip()
    return rest or (title or "").strip()


# House boilerplate posing as lots. Auction software pads catalogs with
# rows like "More Lots Loading....." and "Pick Up Location" — there is no
# item, so any money or model time spent pricing one produces a confident
# number for nothing (a placeholder priced at $474.19 off a motorcycle part
# and a stamp album; a pickup-location row hallucinated into a $7,734
# building). Full-title match only: "Preview" alone is boilerplate,
# "Preview Dresser" is furniture.
_PLACEHOLDER_RE = re.compile(
    r"^\s*(?:"
    r"more +lots +(?:loading|coming|to +come|being +added).*"
    r"|lots? +loading"
    r"|pick[ -]?up +(?:location|info(?:rmation)?|details|instructions|only).*"
    r"|preview(?: +(?:night|day|info(?:rmation)?|times?|hours?))?"
    r"|payment +(?:info(?:rmation)?|details|instructions)"
    r"|shipping +(?:info(?:rmation)?|details|instructions|available)"
    r"|terms(?: +(?:and|&) +conditions)?(?: +of +sale)?"
    r"|auction +(?:info(?:rmation)?|details|terms)"
    r"|removal(?: +(?:info(?:rmation)?|details|times?|day))?"
    r"|welcome(?: +to +.{0,40})?"
    r"|thank +you.{0,40}"
    r"|(?:test|sample) +lot"
    r"|do +not +bid.*"
    r"|read +(?:before +bidding|description|terms).*"
    # Policy announcements, optionally led by a year: "2026 PICK UP POLICY
    # UPDATE - PLEASE READ!!!" was priced at $150 off 28 comps while the
    # model itself noted 'no item to resell'. The tail is bounded to
    # announcement vocabulary — "1943 Payment Options Ledger Book" is an
    # antique, and a greedy tail would have silenced it.
    r"|(?:\d{4} +)?(?:overview +of +)?(?:updated? +)?"
    r"(?:pick[ -]?up|shipping|payment|bidding|auction) +"
    r"(?:polic(?:y|ies)|options?|schedules?|updates?|changes?)"
    r"(?: *(?:[&+]|and)? *(?:polic(?:y|ies)|options?|schedules?|updates?|changes?))*"
    r"(?: *[-–—:]* *please +read!*)?"
    r")[\s.!*_\-]*$",
    re.IGNORECASE)


def is_placeholder_title(title: str) -> bool:
    """True when a lot 'title' is catalog boilerplate, not an item."""
    return bool(title) and bool(_PLACEHOLDER_RE.match(title))


# --- Titled vehicles ----------------------------------------------------
from .. import config as _config  # noqa: E402 — regexes live with their kin

_VEH_CATEGORY_RE = re.compile(_config.VEHICLE_CATEGORY, re.I)
_VEH_CATEGORY_GUARD_RE = re.compile(_config.VEHICLE_CATEGORY_GUARD, re.I)
_VEH_NOUNS_RE = re.compile(_config.VEHICLE_NOUNS, re.I)
_VEH_MARKERS_RE = re.compile(_config.VEHICLE_MARKERS, re.I)
_VEH_TOY_GUARD_RE = re.compile(_config.VEHICLE_TOY_GUARD, re.I)


def is_titled_vehicle(title: str, category: str | None = None) -> bool:
    """True when the lot is a DMV-paperwork vehicle, not a parcel.

    Category first — the platforms label vehicles cleanly ("Automobiles/
    Cars", "SUV", "Motor Pool") — then title evidence: an unambiguous
    vehicle noun, or paperwork/odometer/year+make markers. Toys, models,
    parts and accessory lots stay out on either path."""
    title = title or ""
    if _VEH_TOY_GUARD_RE.search(title):
        return False
    cat = category or ""
    if (_VEH_CATEGORY_RE.search(cat)
            and not _VEH_CATEGORY_GUARD_RE.search(cat)):
        return True
    return bool(_VEH_NOUNS_RE.search(title)
                or _VEH_MARKERS_RE.search(title))


def price_from_title(title: str) -> Optional[dict]:
    """A comps-shaped result built from the title's retail price, or None.

    Same shape as lookup_comps so callers can use the two interchangeably.
    comp_count is 1 — a single data point, but an authoritative one: the
    price the item actually sells for new.
    """
    retail = retail_from_title(title)
    if retail is None:
        return None
    est = round(retail * MSRP_REALIZATION, 2)
    return {
        "est_resale": est,
        "price_low": round(est * 0.75, 2),
        "price_high": round(est * 1.25, 2),
        "comp_count": 1,
        "price_source": f"retail ${retail:g} in title ×{MSRP_REALIZATION:g}",
        "comps": [{"price": retail, "title": "retail price printed in the lot title",
                   "url": None, "date": None, "kind": "retail"}],
    }


# A printed retail claim at or above this gets a market cross-check. Below
# it, being wrong costs a few dollars and the check costs comp quota; above
# it, an inflated sticker mints a false gold mine — a "$556 retail" racing
# wheel whose used market is ~$130 was badged GOLD MINE at a $111 max bid.
RETAIL_VERIFY_MIN = 150.0


def verified_title_price(title: str, search_title: str | None = None) -> Optional[dict]:
    """price_from_title, cross-checked against the market when the claim is
    big enough to hurt.

    Liquidation houses print MSRPs that can be stale, list-price fiction,
    or plain wrong — the claim is a data point, not an appraisal. Cheap
    claims pass through untouched (zero-cost pricing is the whole feature);
    expensive ones get a comp lookup and the LOWER answer wins. No market
    data leaves the claim standing, labeled as unchecked.
    """
    titled = price_from_title(title)
    if titled is None:
        return None
    retail = retail_from_title(title)
    if retail is None or retail < RETAIL_VERIFY_MIN:
        return titled
    market = lookup_comps(search_title or title_without_retail_prefix(title)
                          or title)
    if market["est_resale"] and float(market["est_resale"]) < float(titled["est_resale"]):
        market = dict(market)
        market["price_source"] += (
            f" — beat the retail ${retail:g} claim "
            f"(×{MSRP_REALIZATION:g} would say ${titled['est_resale']:g})")
        return market
    titled = dict(titled)
    titled["price_source"] += (" (market-checked)" if market["est_resale"]
                               else " (no comps to check the claim)")
    return titled


# Active eBay listings are ASKING prices — what sellers hope for, often for
# new stock — while we're valuing a used lot from an auction. Realized sale
# prices run well below asking, so discount them. Sold-price sources
# (SoldComps) are already realized and get no discount.
# Tune with ACTIVE_REALIZATION; 1.0 disables the adjustment.
ACTIVE_REALIZATION = float(os.environ.get("ACTIVE_REALIZATION", "0.65"))

_PRICE_MIN, _PRICE_MAX = 0.99, 50000.0
_MIN_FULL_COMPS = 3
_QUERY_WORD_CAPS = (6, 4, 3)

_STOPWORDS = {"the", "and", "for", "with", "of", "to", "in", "on", "a", "an",
              "by", "or", "new", "used", "set", "size"}

_CONDITION_NOISE = re.compile(
    r"\b(very good|like new|brand new|open box|no in packaging|in original packaging"
    r"|no packaging|condition|damaged|untested|for parts|as-?is|sealed|unopened"
    r"|unused|new|used|good|fair|poor|mint|excellent)\b",
    re.IGNORECASE,
)
_BULK_RE = re.compile(
    r"lot of \d+|\d+\s*(pcs|pieces|cars|count)\b|collection|bundle|huge lot"
    r"|large lot|case of|wholesale|dealer lot|estate lot"
    # Multi-packs: a "3 Pack" wheeled-hamper listing was setting the price of
    # a single laundry basket.
    r"|\d+\s*-?\s*pack\b|pack of \d+|set of \d+|\bpair of\b|\b\d+x\s",
    re.IGNORECASE,
)
_NOS_RE = re.compile(
    r"\bNOS\b|new old stock|\bMIB\b|\bNIB\b|\bMISB\b|sealed|unopened"
    r"|new in (box|package)|factory[- ]sealed|brand[- ]new|deadstock",
    re.IGNORECASE,
)
_SPECIFIC_RE = re.compile(
    r"#\d+|\b(CGC|PSA|BGS|SGC|CBCS|ANACS)\b|1st edition|\b(19|20)\d{2}\b"
    r"|autograph|signed|\bauto\b|sealed",
    re.IGNORECASE,
)


# ------------------------------------------------------------- query building

def clean_title(title: str) -> str:
    """Strip auction-listing noise so the title works as a marketplace query."""
    t = title or ""
    # A house that types "Sterlign" gets comps for plated pieces: eBay's
    # sterling listings don't carry the typo (2026-12-28).
    t = re.sub(r"\bsterl(?:ign|in|lng)\b", "Sterling", t, flags=re.I)
    t = re.sub(r"\$\d+(\.\d+)?", " ", t)                      # retail-value hints poison search
    t = re.sub(r"\b(retail( value)?|msrp|est(imated)? (value|worth))\b", " ", t, flags=re.I)
    t = re.sub(r"^qty[-: ]*\d+\s*", "", t, flags=re.I)
    t = _CONDITION_NOISE.sub(" ", t)
    t = re.sub(r"\((.{0,25})\)", " ", t)                       # short parentheticals
    t = re.sub(r"[,;:/\\|-]+", " ", t)                          # eBay treats " - " as NOT
    t = re.sub(r"\s+", " ", t).strip()
    # pop trailing connector fragments
    words = t.split()
    while words and (words[-1].lower() in {"and", "or", "the", "with", "for", "&"}
                     or len(words[-1]) == 1):
        words.pop()
    return " ".join(words)


# Measurement-ish trailing tokens ("18x21", '21"', "12in", "30cm", "5pc").
# These are NOT the item noun, and keeping one as the anchor word produced
# queries like "Antique Still Life 18x21" that match almost nothing — the
# handful of listings that do match then price the lot off an anecdote.
_DIMENSION_RE = re.compile(
    r"""^(?:\d+(?:[.,]\d+)?\s*(?:x|by)\s*\d+(?:[.,]\d+)?  # 18x21
        |\d+(?:[.,]\d+)?\s*(?:"|''|in|inch|inches|cm|mm|ft|lb|lbs|oz|pc|pcs|pk)
        |\d+(?:[.,]\d+)?)$""",
    re.IGNORECASE | re.VERBOSE)

# Trailing qualifier words that describe the listing, not the item. The AI
# enrichment step appends these freely ("...Impact Driver Tool Only" for a
# bare tool with no battery), and anchoring on one produced four variants
# ending in "Only" - "DeWalt DCF825 Only" - a phrase no eBay seller has ever
# typed. Four empty queries, four API requests burned, and the empties cached
# for a week. Condition words (new, used, untested, sealed) never reach here:
# clean_title strips them first.
_ANCHOR_SKIP = frozenset({
    "only", "nib", "mib", "nos", "nwt", "nwot", "misb", "lot", "pair",
    "bundle", "each", "ea", "boxed", "oem", "genuine", "works", "working",
    "tested", "pc", "pcs", "piece", "pieces",
})


# ------------------------------------------------ invented identifiers

# A quantity the AI's title claims: bulk, wholesale, "lot of 12", "3 pack".
# Separate from _BULK_RE (the comp filter) because this one has to catch
# "Huge Bulk Lot" - the comp filter never will, because the query itself
# claims bulk, so every bulk comp "matches".
_QUANTITY_CLAIM_RE = re.compile(
    r"\b(?:huge|bulk|wholesale|massive|large|big)\s+(?:lot|bundle|collection)\b"
    r"|\blot of \d+\b|\b\d+\s*(?:pcs|pieces|pack|count)\b|\bset of \d+\b"
    r"|\bpair of\b|\b\d+x\b|\bbundle\b|\bwholesale\b",
    re.IGNORECASE)
# A dot is kept inside a number, so "4.42g" is one token - split at the dot
# it became "42g", an impossible weight that read as an invention.
_IDENT_TOKEN_RE = re.compile(
    r"#\d{1,6}\b|\b[A-Za-z0-9](?:[A-Za-z0-9-]|\.(?=\d))+\b")

# What the AI SAW, not what it claims the item IS: a weight read off the
# house's scale photo ("4.42g"), a length or size ("15in", "8-9in",
# "2x6.5ft"), a layout ("3-Row"). None of these changes what the comps
# search is for, and on 2026-10-03 they were 17 of 37 identity flags - every
# one false, each keeping a lot (an $1,006 pair of 18K ruby earrings among
# them) from being a gold mine.
_NUM = r"\d+(?:\.\d+)?"
_MEASUREMENT_RE = re.compile(
    rf"^(?:{_NUM}(?:-{_NUM})?(?:g|gr|grams?|dwt|ct|ctw|tcw|oz|kg|lbs?|mm|cm|in|inch|inches|ft)"
    rf"|{_NUM}x{_NUM}(?:ft|in|cm|mm)?"
    r"|\d+-(?:row|rows|strand|strands|tier|tiers|stone|stones|piece|pc|pcs))$",
    re.IGNORECASE)

# BOLO entries that name what something is made of or its style - not a
# maker. "Sterling silver" on a listing that says "Sterling", "Solid gold"
# on one that says "14K": the AI asserted nothing new.
_NOT_A_BRAND = {"precious_metal", "vintage_jewelry", "y2k"}


def _squash(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _names_present(label: str, src_squashed: str) -> bool:
    """Whether the listing names any maker in a BOLO label. A label can list
    several ("James Avery + Brighton + Pandora") or run long ("American Girl
    Pleasant Company"); each name counts as present by its first two words,
    so a listing that says "American Girl" is not told it never did."""
    for part in re.split(r"[+/,()]", label or ""):
        words = part.split()
        if not words:
            continue
        if _squash(" ".join(words[:2])) in src_squashed:
            return True
    return False


def invented_identifiers(source_text: str, enriched_title: str, bolo=None) -> list[str]:
    """Identifiers the AI's title asserts that the listing text never had.

    Three families, each behind a real mispricing. A model or part number:
    "DR-M11" for a deck whose badge read DRM-555, priced against three-head
    decks worth four times as much. A card number: "#221", the Topps
    number, on an Upper Deck card - $771 for a $56 card. A quantity claim:
    "Huge Bulk Lot" for ten loose discs, which pulled comps for 650-disc
    lots. A fourth, a brand the listing never named, is checked through the
    BOLO matcher when one is passed.

    Presence is judged on squashed text - case, spaces and punctuation
    removed - so "DRM-555" in the title is covered by "DRM555" in the
    listing. The description counts as listing text; pass title and
    description together. Returns the claims as they appear in the AI
    title, deduplicated, at most five.
    """
    if not enriched_title:
        return []
    src = _squash(source_text)
    found: list[str] = []
    for m in _IDENT_TOKEN_RE.finditer(enriched_title):
        tok = m.group(0)
        is_card_number = tok.startswith("#")
        mixed = any(c.isdigit() for c in tok) and any(c.isalpha() for c in tok)
        if not (is_card_number or mixed):
            continue
        if len(_squash(tok)) < 3:
            continue
        if _MEASUREMENT_RE.match(tok):
            continue
        if _squash(tok) not in src:
            found.append(tok)
    claim = _QUANTITY_CLAIM_RE.search(enriched_title)
    if claim and not _QUANTITY_CLAIM_RE.search(source_text or ""):
        found.append(claim.group(0))
    # A Funko variant the listing never claimed - "Chase", "Signed", "SDCC"
    # multiply a pop's value and are exactly what a vision pass guesses.
    found.extend(funko.variant_claims(source_text, enriched_title))
    if bolo is not None:
        try:
            hit = bolo.match(enriched_title) or {}
            claimed = hit.get("brand")
            actual = (bolo.match(source_text) or {}).get("brand")
            if (claimed and claimed != actual
                    and hit.get("category") not in _NOT_A_BRAND
                    and not _names_present(claimed, src)):
                found.append(claimed)
        except Exception:  # noqa: BLE001 - the matcher is a bonus signal, never a blocker
            pass
    out: list[str] = []
    for f in found:
        if f not in out:
            out.append(f)
    return out[:5]


def query_variants(title: str) -> list[str]:
    """Progressively shorter queries. eBay returns zero results for very long
    queries; 4-6 words is the sweet spot. When truncating, always keep the
    LAST MEANINGFUL word — enriched titles end with the item-type noun
    ("...Ironwood 18 Head Statue"), and dropping it comps a statue against
    generic 'vintage african' listings. Trailing dimensions and listing
    qualifiers ("Tool Only", "NIB", "Pair") are skipped when picking that
    anchor; they describe the item, they don't identify it."""
    cleaned = clean_title(title)
    words = cleaned.split()
    # Anchor on the last token that names the item.
    anchor_idx = len(words) - 1
    while anchor_idx > 0 and (_DIMENSION_RE.match(words[anchor_idx])
                              or words[anchor_idx].lower() in _ANCHOR_SKIP):
        anchor_idx -= 1
    anchor = words[anchor_idx:anchor_idx + 1]
    variants, seen = [], set()

    def add(tokens):
        v = " ".join(tokens)
        if len(v) >= 5 and v.lower() not in seen:
            seen.add(v.lower())
            variants.append(v)

    add(words[:8])  # near-full title first — most specific match wins
    # The short ones have no room for a decade: it took the slot of the word
    # that names the piece ("1940s Lampwork Necklace", the bird gone).
    words = [w for w in words if not _DECADE_RE.fullmatch(w)] or words
    for cap in _QUERY_WORD_CAPS:
        if len(words) > cap:
            head = [w for w in words[:cap - 1] if w != anchor[0]]
            add(head + anchor)  # keep the item noun, not a stray dimension
        else:
            add(words[:cap])
    return variants


# ------------------------------------------------------------------ filtering

def _tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]{3,}", (text or "").lower())
            if t not in _STOPWORDS}


# A decade is an era, not an identity, and sellers write it on anything old.
# "1940s Lampwork Glass Necklace" passed ten 1940s glass necklaces on the
# decade's word and priced a lampwork BIRD necklace off rhinestones and fruit
# beads (flagged "not from the same era", 2026-12-28). Only the written-out
# decade: "1940 nickel" keeps its year.
_DECADE_RE = re.compile(r"\b(?:1[789]|20)\d0['\u2019]?s\b", re.IGNORECASE)


def _relevant(query: str, comp_title: str) -> bool:
    """Comp counts only if enough query tokens (prefix-)match its title.
    Consistently-priced-but-WRONG comps are invisible to variance checks —
    this filter is what catches them. Specific queries (4+ meaningful words,
    e.g. enriched vision titles) demand a 2/3 match; short ones settle for
    half, or they'd never match anything. A decade in the query still counts
    toward how many words must match, but never as one that did."""
    if not comp_title:
        return True
    asked, c = _tokens(query), _tokens(comp_title)
    q = _tokens(_DECADE_RE.sub(" ", query))
    if not q:
        return True
    hits = sum(1 for qt in q
               if any(ct.startswith(qt) or qt.startswith(ct) for ct in c))
    n = len(asked)
    needed = math.ceil(n * 2 / 3) if n >= 4 else math.ceil(n / 2)
    return hits >= min(needed, len(q))


# Model codes mix letters and digits (U818A, F181W, HS290, 505-626) and ARE
# the product's identity — a "Holy Stone U818A" priced off an F181W, or a
# "Grand Gourmet" roaster priced off "Gourmet Standard", is a wrong comp.
# Dimensions (10x10, 8x10) and short capacity tags (53L, 14L) are excluded.
_MODEL_RE = re.compile(
    r"\b(?![\d]+x[\d]+\b)(?=[a-z0-9-]*[a-z])(?=[a-z0-9-]*\d)[a-z0-9][a-z0-9-]{3,}\b",
    re.IGNORECASE,
)


def _model_codes(text: str) -> set[str]:
    return {m.group(0).lower() for m in _MODEL_RE.finditer(text or "")}


def _model_match(query: str, comp_title: str) -> bool:
    """If the query names a specific model, the comp has to name it too."""
    codes = _model_codes(query)
    if not codes:
        return True
    comp = (comp_title or "").lower()
    return any(c in comp for c in codes)


# The stone is the item. "10K Yellow Gold Natural Jade Band Ring" shares six
# of its seven words with "10K Yellow Gold Natural Diamond Band Ring", so the
# word filter passed seven diamond, emerald and tanzanite rings ($599-$799)
# and priced a jade ring at $599 - the four real jade comps said $80-$425.
# If the lot names a stone, a comp must name one of the same stones.
# "Diamond cut" is a chain style, not a stone, so it is taken out first.
_STONES = (
    "jade|jadeite|nephrite|emerald|ruby|rubies|sapphire|opal|turquoise|garnet|"
    "pearl|amethyst|topaz|diamond|onyx|coral|lapis|tanzanite|peridot|aquamarine|"
    "citrine|tourmaline|moonstone|amber|larimar|malachite|carnelian|morganite|"
    "alexandrite|spinel|moissanite|cameo|tiger'?s?\s*eye")
_STONE_RE = re.compile(rf"\b({_STONES})s?\b", re.IGNORECASE)
_DIAMOND_CUT_RE = re.compile(r"\bdiamond[\s-]*cut\b", re.IGNORECASE)
_STONE_SAME = {"jadeite": "jade", "nephrite": "jade", "rubies": "ruby"}


def _stones(text: str) -> set[str]:
    t = _DIAMOND_CUT_RE.sub(" ", text or "")
    out = set()
    for m in _STONE_RE.finditer(t):
        w = re.sub(r"[^a-z]", "", m.group(1).lower())
        w = "tigerseye" if w.startswith("tiger") else w
        out.add(_STONE_SAME.get(w, w))
    return out


def _stone_match(query: str, comp_title: str) -> bool:
    """If the lot names a stone, the comp has to name one of the same."""
    want = _stones(query)
    if not want:
        return True
    theirs = _stones(comp_title)
    # "Diamond Moissanite" is moissanite: it sells for a tenth of diamond,
    # so neither can price the other however both are worded.
    if ("moissanite" in want) != ("moissanite" in theirs) and "diamond" in want | theirs:
        return False
    if "moissanite" in want:
        return True
    return bool(want & theirs)


def wrong_stones(title: str, comps: list | None, comp_count: int | None = None) -> str | None:
    """Why the saved comps can't price this stone, or None. For lots priced
    before the check read the lot's title: a silver emerald ring sat at $157
    on a lab diamond, a smoky quartz, a sapphire and a moissanite. When more
    comps were found than are saved, the ones not saved may be right, so
    only a set with no match at all counts."""
    titles = [c.get("title") for c in (comps or []) if c.get("title")]
    if not titles or not _stones(title):
        return None
    bad = sum(1 for t in titles if not _stone_match(title, t))
    all_seen = (comp_count or 0) <= len(titles)
    if bad < len(titles) and not (all_seen and bad * 2 > len(titles)):
        return None
    return (f"priced from sales of other stones ({bad} of {len(titles)} don't say "
            f"{' or '.join(sorted(_stones(title)))})")


# What a piece depicts, or the rare way it was made, is what collectors pay
# for: a bird necklace is not priced by a bead necklace. If the lot names any
# of these, a comp must share at least one - and the figure outranks the
# technique: a plain lampwork bead necklace at $12 is not a comp for lampwork
# birds. Read off the lot's own title, not
# the search, because the shortened searches are where "bird" gets dropped.
# Left out on purpose: names that are mostly brands or other things (jaguar,
# mustang, ram, bat, buck, crane) and flowers, which are on everything.
_BIRDS = ("bird", "bluebird", "hummingbird", "swallow", "sparrow", "parrot", "cockatoo",
          "peacock", "owl", "eagle", "swan", "flamingo", "rooster", "penguin", "toucan")
_MOTIFS = {
    **{b: (b,) for b in _BIRDS},
    "bird": _BIRDS,
    "butterfly": ("butterfly", "butterflies"), "dragonfly": ("dragonfly", "dragonflies"),
    "bee": ("bee", "bumblebee"), "beetle": ("beetle", "scarab"), "scarab": ("scarab", "beetle"),
    "spider": ("spider",), "ladybug": ("ladybug",),
    "lizard": ("lizard", "gecko", "salamander"), "gecko": ("gecko", "lizard"),
    "snake": ("snake", "serpent"), "serpent": ("serpent", "snake"),
    "frog": ("frog", "toad"), "turtle": ("turtle", "tortoise"),
    "fish": ("fish", "koi", "goldfish"), "seahorse": ("seahorse",), "dolphin": ("dolphin",),
    "cat": ("cat", "kitten", "kitty"), "dog": ("dog", "puppy", "poodle", "scottie", "dachshund"),
    "horse": ("horse", "pony", "equestrian"), "elephant": ("elephant",),
    "panther": ("panther", "leopard"), "leopard": ("leopard", "panther"),
    "lion": ("lion",), "monkey": ("monkey",), "bear": ("bear",), "rabbit": ("rabbit", "bunny"),
    "dragon": ("dragon",), "angel": ("angel", "cherub"), "cherub": ("cherub", "angel"),
    "mermaid": ("mermaid",), "buddha": ("buddha",), "skull": ("skull",),
    "lampwork": ("lampwork", "lampworked"), "millefiori": ("millefiori",),
    "cloisonne": ("cloisonne", "cloisonn\u00e9"), "micromosaic": ("micromosaic", "micro mosaic"),
    "scrimshaw": ("scrimshaw",),
}
# "Cat 6 cable" and "cat's eye" are not cats.
_NOT_A_MOTIF_RE = re.compile(r"\bcat\s*-?\s*\d\w*|\bcat'?s?[\s-]*eyes?\b", re.IGNORECASE)
_MOTIF_RES = {m: re.compile(rf"\b(?:{'|'.join(same)})(?:s|es)?\b", re.IGNORECASE)
              for m, same in _MOTIFS.items()}


def _motifs(title: str) -> list[str]:
    t = _NOT_A_MOTIF_RE.sub(" ", title or "")
    return [m for m in _MOTIFS if re.search(rf"\b{m}(?:s|es)?\b", t, re.IGNORECASE)
            or (m in ("butterfly", "dragonfly") and _MOTIF_RES[m].search(t))]


_TECHNIQUES = {"lampwork", "millefiori", "cloisonne", "micromosaic", "scrimshaw"}


def _motif_match(title: str, comp_title: str) -> bool:
    """If the lot is a bird, the comp has to be one. If it only names a
    technique, the comp has to share that."""
    want = _motifs(title)
    if not want:
        return True
    want = [m for m in want if m not in _TECHNIQUES] or want
    comp = _NOT_A_MOTIF_RE.sub(" ", comp_title or "")
    return any(_MOTIF_RES[m].search(comp) for m in want)


# An old piece is not priced by a new one. With the decade no longer a match,
# a 1940s necklace came back at $15.74 off modern lampwork (2026-12-28). A lot
# described as old needs comps that say they are old too; if both name a
# decade, within ERA_YEARS of each other, since sellers date things loosely.
ERA_YEARS = 20
_OLD_RE = re.compile(
    r"\b(?:vintage|vtg|vntg|antique|victorian|edwardian|georgian|art\s+(?:deco|nouveau)|"
    r"mid[\s-]*century|mcm|retro)\b"
    # "MCM Style", "Victorian-inspired": a look, not an age.
    r"(?![\s-]*(?:style|styled|inspired|look)\b)", re.IGNORECASE)
_YEAR_RE = re.compile(r"\b(1[789]\d)\d(?:['\u2019]?s)?\b", re.IGNORECASE)
_SHORT_DECADE_RE = re.compile(r"(?<![\d.$])['\u2019]?([2-9]0)['\u2019]?s\b", re.IGNORECASE)


_MEASURE_RE = re.compile(r"[\d.]+(?:g|gr|grams?|k|kt|ct|ctw|tcw|dwt|oz|mm|cm|in|inch|l|lb|lbs)$",
                         re.IGNORECASE)


def _decades(text: str) -> set[int]:
    """"1940s-50s" -> {1940, 1950}; "c. 1945" -> {1940}."""
    t = text or ""
    return ({int(m.group(1)) * 10 for m in _YEAR_RE.finditer(t)}
            | {1900 + int(m.group(1)) for m in _SHORT_DECADE_RE.finditer(t)})


def _era_match(title: str, comp_title: str) -> bool:
    """If the lot is described as old, the comp has to be described so too."""
    named = {int(re.match(r"\d{4}", m.group(0)).group(0)) for m in _DECADE_RE.finditer(title or "")}
    named = {d for d in named if d < 2000}
    if not named and not _OLD_RE.search(title or ""):
        return True
    # A model number already pins the piece: any Coleman 220J is the right one,
    # whether or not its seller wrote "vintage". Weights and sizes don't count.
    if any(not _NOT_A_MODEL_RE.match(c) and not _MEASURE_RE.match(c)
           for c in _model_codes(title)):
        return True
    theirs = _decades(comp_title)
    if named and theirs:
        return any(abs(a - b) <= ERA_YEARS for a in named for b in theirs)
    return bool(theirs or _OLD_RE.search(comp_title or ""))


def _quantity_match(query: str, comp_title: str) -> bool:
    return bool(_BULK_RE.search(query)) == bool(_BULK_RE.search(comp_title or ""))


# Kids vs adult apparel price entirely differently — a kids Nike hoodie
# priced off adult listings is a wrong comp. If the query declares an
# audience, comps declaring the OPPOSITE audience are rejected; silent
# comps still count (requiring the token would empty the comp pool).
# "jr"/"junior" deliberately absent — sports cards ("Griffey Jr") collide.
_KID_RE = re.compile(
    r"\b(kids?|youth|toddlers?|infants?|baby|babies|boys?|girls?|child|childrens?)\b",
    re.IGNORECASE)
_ADULT_RE = re.compile(r"\b(men'?s?|women'?s?|ladies|adult)\b", re.IGNORECASE)


def _audience_match(query: str, comp_title: str) -> bool:
    comp = comp_title or ""
    if _KID_RE.search(query) and _ADULT_RE.search(comp) and not _KID_RE.search(comp):
        return False
    if _ADULT_RE.search(query) and _KID_RE.search(comp) and not _ADULT_RE.search(comp):
        return False
    return True



# Items that were never sold at retail: club gifts, loyalty premiums,
# giveaways. They carry the brand and often the same shape as the real
# product, so a keyword comp search lands squarely on the retail range -
# which is how a Swarovski SCS renewal gift worth about $25 came back at
# $370 off twenty genuine sold comps for actual crystal eggs.
#
# The asymmetry matters. A giveaway comped against retail is inflated by an
# order of magnitude; a retail item comped against a giveaway is dragged
# down, which is the safe direction. So the rule fires one way only: if the
# LOT is a giveaway, its comps must be giveaways too.
_PROMO_RE = re.compile(
    r"\b(?:"
    r"scs|crystal\s+society|"
    r"member(?:ship)?\s+(?:gift|exclusive|piece)|"
    r"renewal\s+gift|loyalty\s+gift|club\s+(?:gift|piece|exclusive)|"
    r"gift\s+with\s+purchase|gwp|free\s+gift|"
    r"not\s+for\s+resale|nfr|"
    r"promotional\s+(?:item|giveaway)|giveaway|"
    r"dealer\s+(?:gift|premium)|advertising\s+premium"
    r")\b",
    re.IGNORECASE)


def _promo_match(query: str, comp_title: str) -> bool:
    """False when a giveaway is being priced against retail stock.

    One-directional on purpose - see _PROMO_RE. Only the lot being a
    giveaway constrains what may comp it.
    """
    if not _PROMO_RE.search(query or ""):
        return True
    return bool(_PROMO_RE.search(comp_title or ""))


def _iqr_filter(prices: list[float]) -> list[float]:
    if len(prices) < 4:
        return prices
    q1, _, q3 = statistics.quantiles(prices, n=4)
    fence = 1.5 * (q3 - q1)
    return [p for p in prices if q1 - fence <= p <= q3 + fence]


def _iqr_records(comps: list[dict]) -> list[dict]:
    """_iqr_filter over comp records — same fences, but each surviving price
    keeps its evidence (title, url, date) attached for display."""
    if len(comps) < 4:
        return comps
    q1, _, q3 = statistics.quantiles([c["price"] for c in comps], n=4)
    fence = 1.5 * (q3 - q1)
    return [c for c in comps if q1 - fence <= c["price"] <= q3 + fence]


# ---------------------------------------------------------------- comp sources

# --- SoldComps pacing ------------------------------------------------------
# One lot asks for up to four query variants, the worker runs three lots at
# once, and an itemised lot asks four per item — so a single "enrich these"
# could fire fifty requests in a second or two. That earned a wall of HTTP
# 429s, and because a 429 returned "no comps" the lot quietly fell through to
# eBay ASKING prices. The rate limit wasn't just noise in the log; it was
# silently swapping real sold data for the weaker signal.
SOLDCOMPS_RPS = float(os.environ.get("SOLDCOMPS_RPS", "2"))
SOLDCOMPS_MAX_RETRIES = int(os.environ.get("SOLDCOMPS_MAX_RETRIES", "3"))
# Repeated variants of similar titles ("Vintage Souvenir Plates Set" vs
# "Vintage Souvenir Set") ask the same thing minutes apart. Sold prices over
# a 90-day window don't move in fifteen minutes.
SOLDCOMPS_CACHE_SECONDS = float(os.environ.get("SOLDCOMPS_CACHE_SECONDS", "900"))
_CACHE_MAX_ENTRIES = 2000
# After this many 429s in a row, stop asking for a while. Pacing should keep
# us clear; if it hasn't, the budget is gone and hammering only makes the
# backoff worse for everything behind us.
_BREAKER_THRESHOLD = 5
_BREAKER_COOLDOWN = float(os.environ.get("SOLDCOMPS_COOLDOWN_SECONDS", "120"))
# A Retry-After at or above this means the quota is gone rather than the
# request rate being too high. Pacing cannot help; only time or a bigger plan
# can, so back off hard instead of burning worker minutes on doomed retries.
_QUOTA_WALL_SECONDS = float(os.environ.get("SOLDCOMPS_QUOTA_WALL_SECONDS", "10"))
_QUOTA_COOLDOWN = float(os.environ.get("SOLDCOMPS_QUOTA_COOLDOWN_SECONDS", "900"))
# How long one request may take. A lot asks for up to four variants in a
# row, so during the Sept 27 outage (202 read timeouts) a single lot sat for
# 4 x 40s before falling through to active listings. Connecting gets its own
# short limit: a host that won't answer the handshake isn't going to.
SOLDCOMPS_TIMEOUT_SECONDS = float(os.environ.get("SOLDCOMPS_TIMEOUT_SECONDS", "25"))
_CONNECT_TIMEOUT_SECONDS = 5.0
# Timeouts in a row that mean the service is down rather than one query
# being slow. Past this, pause like the 429 breaker does: every lot behind
# us would otherwise wait out the same timeout, per variant.
_TIMEOUT_BREAKER_THRESHOLD = int(os.environ.get("SOLDCOMPS_TIMEOUT_BREAKER", "3"))


class _Throttle:
    """Least-surprising rate limiter: hand out evenly spaced slots.

    Shared by every worker thread, so the limit is a property of the process
    rather than of one call site. The sleep happens OUTSIDE the lock — held
    through the sleep, threads would serialise instead of pipelining.
    """

    def __init__(self, rps: float):
        self._interval = 1.0 / rps if rps > 0 else 0.0
        self._lock = threading.Lock()
        self._next = 0.0

    def wait(self) -> None:
        if self._interval <= 0:
            return
        with self._lock:
            now = time.monotonic()
            slot = max(now, self._next)
            self._next = slot + self._interval
        delay = slot - time.monotonic()
        if delay > 0:
            time.sleep(delay)


_throttle = _Throttle(SOLDCOMPS_RPS)
# What the current thread's lookups cost, for the enrichment timings. The
# comps step used to be one number covering every query variant, the
# throttle queue and any eBay fallback, so a slower step could not say
# whether SoldComps got slower or a lot asked it more. Per thread because
# the worker enriches several lots at once, one per thread.
_usage = threading.local()


def soldcomps_usage_reset() -> None:
    _usage.calls = 0
    _usage.http_ms = 0.0
    _usage.cached = 0


def soldcomps_usage() -> dict:
    """Requests sent, their time on the wire, and answers served from cache
    since the last reset on this thread."""
    return {"calls": getattr(_usage, "calls", 0),
            "http_ms": round(getattr(_usage, "http_ms", 0.0), 1),
            "cached": getattr(_usage, "cached", 0)}


def _usage_add(*, calls: int = 0, http_ms: float = 0.0, cached: int = 0) -> None:
    _usage.calls = getattr(_usage, "calls", 0) + calls
    _usage.http_ms = getattr(_usage, "http_ms", 0.0) + http_ms
    _usage.cached = getattr(_usage, "cached", 0) + cached
_cache: dict[str, tuple[float, list]] = {}
_cache_lock = threading.Lock()
_breaker_lock = threading.Lock()
_consecutive_429 = 0
_consecutive_timeouts = 0
_blocked_until = 0.0


def _cache_get(key: str):
    with _cache_lock:
        hit = _cache.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        if hit:
            _cache.pop(key, None)
    return None


def _cache_put(key: str, value: list) -> None:
    with _cache_lock:
        if len(_cache) >= _CACHE_MAX_ENTRIES:
            _cache.clear()          # crude, but this is a cache, not a store
        _cache[key] = (time.monotonic() + SOLDCOMPS_CACHE_SECONDS, value)


def _breaker_open() -> bool:
    with _breaker_lock:
        return time.monotonic() < _blocked_until


def _open_breaker(reason: str, seconds: float | None = None) -> None:
    """Stop asking for a while, and say why in terms the log reader can act on."""
    global _blocked_until
    cooldown = _QUOTA_COOLDOWN if seconds is None else seconds
    with _breaker_lock:
        if time.monotonic() < _blocked_until:
            return                      # already paused; don't re-log per call
        _blocked_until = time.monotonic() + cooldown
    logger.warning(
        "SoldComps unavailable (%s) — pausing sold-comp lookups for %.0fs. "
        "Prices set during this window come from eBay ACTIVE listings, which "
        "are asking prices, not sold ones.", reason, cooldown)


def _note_429() -> None:
    global _consecutive_429, _blocked_until
    with _breaker_lock:
        _consecutive_429 += 1
        over = _consecutive_429 >= _BREAKER_THRESHOLD
    if over:
        _open_breaker(reason=f"{_consecutive_429} rate limits in a row",
                      seconds=_BREAKER_COOLDOWN)


def _note_timeout() -> None:
    global _consecutive_timeouts
    with _breaker_lock:
        _consecutive_timeouts += 1
        over = _consecutive_timeouts >= _TIMEOUT_BREAKER_THRESHOLD
    if over:
        _open_breaker(reason=f"{_consecutive_timeouts} timeouts in a row",
                      seconds=_BREAKER_COOLDOWN)


def _note_ok() -> None:
    global _consecutive_429, _consecutive_timeouts
    with _breaker_lock:
        _consecutive_429 = 0
        _consecutive_timeouts = 0


def _retry_after_seconds(response, attempt: int) -> float:
    """Honour the server's own Retry-After when it sends one."""
    raw = response.headers.get("Retry-After") if response is not None else None
    if raw:
        try:
            return min(float(raw), 30.0)
        except ValueError:
            pass
    return min(2.0 ** attempt, 30.0)   # 1s, 2s, 4s…



# --- durable cache -------------------------------------------------------
# The in-process cache above is the first hop. This one survives restarts
# and spans jobs, which is where the real saving is: a re-price of the whole
# catalogue within the TTL costs almost no API calls at all.
#
# Seven days because the underlying data is a 90-day trailing window of
# completed sales. It does not move in a week, and pretending otherwise is
# what makes the quota the binding constraint.
COMP_CACHE_DAYS = float(os.environ.get("COMP_CACHE_DAYS", "7"))
# A cache, not an archive - but as many rows as a live lookup can return
# (count is at most 240), or a cached answer prices thinner than a fresh one.
_CACHE_MAX_ITEMS = 240
_db_cache_stats = {"hit": 0, "miss": 0}

# The last replies from SoldComps, for /status. A lookup that comes back
# 200 with zero items logs nothing - the warnings only fire on failure -
# so an outage where the API answers politely and emptily was invisible
# from outside: 1,390 lots drifted onto asking prices with no line
# anywhere saying why. Kept in Postgres, not memory: the worker makes the
# calls and the backend serves /status, and they are different containers,
# so an in-process buffer was unreadable by design. Never holds the key.
SOLDCOMPS_WINDOW_DAYS = 90
_REPLIES_SHOWN = 20
_no_key_noted = False


def _photo_note(items: list) -> str | None:
    """"photos 118 of 120, offers 43": how many sold listings came back with a
    photo, and how many sold on an accepted offer. Counts only, never the
    links or titles, so no listing data reaches the log."""
    rows = [i for i in (items or []) if isinstance(i, dict)]
    if not rows:
        return None
    seen = [listing_extras(i) for i in rows]
    return (f"photos {sum(1 for x in seen if x['image'])} of {len(rows)}, "
            f"offers {sum(1 for x in seen if x['offer'])}")


def _note_response(query: str, status, *, total_items=None, items=None,
                   parsed=None, note=None, duration_ms=None) -> None:
    """Write one reply row. Never raises - a lost trace must not cost the
    lookup that produced it."""
    from ..database import SessionLocal
    from .. import models
    db = None
    try:
        db = SessionLocal()
        db.add(models.ApiReply(
            source="soldcomps", query=(query or "")[:200], status=status,
            total_items=total_items, items=items, parsed=parsed,
            note=(note or "")[:200] or None,
            duration_ms=(round(duration_ms, 1) if duration_ms is not None else None)))
        db.commit()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not record SoldComps reply for %r: %s", query, exc)
    finally:
        if db is not None:
            db.close()


def soldcomps_recent(limit: int = _REPLIES_SHOWN) -> list[dict]:
    """Newest first. Never raises: /status must not go down with the table."""
    from ..database import SessionLocal
    from .. import models
    db = None
    try:
        db = SessionLocal()
        rows = (db.query(models.ApiReply)
                  .filter(models.ApiReply.source == "soldcomps")
                  .order_by(models.ApiReply.id.desc()).limit(limit).all())
        return [{"at": (r.created_at.isoformat(timespec="seconds")
                        if r.created_at else None),
                 "query": r.query, "status": r.status,
                 "total_items": r.total_items, "items": r.items,
                 "parsed": r.parsed, "note": r.note} for r in rows]
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not read SoldComps replies: %s", exc)
        return []
    finally:
        if db is not None:
            db.close()


def _db_cache_get(query: str, source: str):
    """Cached answer, or None. Never raises - a cache that breaks the
    pipeline is worse than no cache."""
    from ..database import SessionLocal
    from .. import models
    db = None
    try:
        db = SessionLocal()
        cutoff = datetime.now(timezone.utc) - timedelta(days=COMP_CACHE_DAYS)
        row = (db.query(models.CompCache)
                 .filter(models.CompCache.query == query,
                         models.CompCache.source == source,
                         models.CompCache.created_at >= cutoff).first())
        if row is None:
            _db_cache_stats["miss"] += 1
            return None
        row.hits = (row.hits or 0) + 1
        db.commit()
        _db_cache_stats["hit"] += 1
        return [_cached_comp(c) for c in (row.payload or [])]
    except Exception as exc:  # noqa: BLE001
        logger.warning("Comp cache read failed for %r: %s", query, exc)
        return None
    finally:
        if db is not None:
            db.close()


_SHIP_TYPES = {"free", "paid", "pickup"}


def shipping_of(item: dict) -> dict:
    """How a sold comp shipped, from SoldComps' shippingType/shippingPrice.

    soldPrice is the item alone. On a free-shipping sale the seller paid the
    postage out of it, so the item netted less than its price - and you sell
    with the buyer paying postage. Recorded and shown first, to see how
    common it is, before deciding how to price it (the user's call,
    2026-11-25). ship: "free" | "paid" | "pickup" | None (not known)."""
    kind = str(item.get("shippingType") or "").lower()
    cost = None
    try:
        cost = round(float(str(item.get("shippingPrice")).replace("$", "").replace(",", "")), 2)
    except (TypeError, ValueError):
        cost = None
    return {"ship": kind if kind in _SHIP_TYPES else None,
            "ship_cost": cost if kind == "paid" else None}


def listing_extras(item: dict) -> dict:
    """The sold listing's photo, and whether it went on an accepted offer.

    image: a title match cannot tell a hologram eagle from a glass bird, and a
    photo can; kept so comps can be compared with the lot's own photos. offer:
    eBay shows the asking price on those, so the buyer may have paid less.
    True | False | None (not known). Recorded only: neither changes a price
    (the user's call, 2026-12-28)."""
    url = item.get("fullResThumbnailUrl")
    url = url.strip() if isinstance(url, str) else ""
    offer = item.get("bestOfferAccepted")
    if isinstance(offer, str):
        offer = {"true": True, "false": False}.get(offer.strip().lower())
    return {"image": url if url.startswith("https://") and len(url) <= 500 else None,
            "offer": offer if isinstance(offer, bool) else None}


def _cached_comp(c) -> dict:
    """One stored comp as the full record the lookup returns. Rows written
    before comps were records hold bare [price, title] pairs."""
    if isinstance(c, dict):
        return c
    price, title = c
    return {"price": float(price), "title": title or "", "url": None,
            "date": None, "kind": "sold"}


def _db_cache_put(query: str, source: str, comps: list) -> None:
    """Keep a lookup's answer for COMP_CACHE_DAYS. Comps are full records
    ({price, title, url, date, kind}); this unpacked them as (price, title)
    pairs, so every write failed with "too many values to unpack" and the
    durable cache never held a thing - each repeat title cost a fresh
    SoldComps request (found in the worker log, 2026-11-25)."""
    from ..database import SessionLocal
    from .. import models
    db = None
    try:
        db = SessionLocal()
        payload = [{"price": float(c["price"]), "title": (c.get("title") or "")[:200],
                    "url": c.get("url"), "date": c.get("date"),
                    "kind": c.get("kind") or "sold",
                    "ship": c.get("ship"), "ship_cost": c.get("ship_cost"),
                    "image": c.get("image"), "offer": c.get("offer")}
                   for c in comps[:_CACHE_MAX_ITEMS]]
        row = (db.query(models.CompCache)
                 .filter(models.CompCache.query == query,
                         models.CompCache.source == source).first())
        if row is None:
            db.add(models.CompCache(query=query, source=source, payload=payload))
        else:
            row.payload = payload
            row.created_at = datetime.now(timezone.utc)
        db.commit()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Comp cache write failed for %r: %s", query, exc)
    finally:
        if db is not None:
            db.close()


def _empty_sold_cache_filter():
    # No jsonb_array_length anywhere: Postgres does not short-circuit OR, and
    # that function throws on a JSON null - which is what SQLAlchemy stores
    # for a Python None in a JSONB column, not SQL NULL. Compare against the
    # empty array instead, and treat anything that is not an array (JSON
    # null, a scalar) as "not an answer" too.
    from sqlalchemy import func, or_
    from .. import models
    p = models.CompCache.payload
    return (models.CompCache.source == "soldcomps",
            or_(p.is_(None),
                func.jsonb_typeof(p) != "array",
                p == func.jsonb_build_array()))


def count_empty_sold_cache() -> int:
    from ..database import SessionLocal
    from .. import models
    db = None
    try:
        db = SessionLocal()
        return db.query(models.CompCache).filter(*_empty_sold_cache_filter()).count()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Comp cache count failed: %s", exc)
        return 0
    finally:
        if db is not None:
            db.close()


def purge_empty_sold_cache() -> int:
    """Delete every cached EMPTY sold answer. Returns rows removed.

    An empty answer is only trustworthy if the API was healthy and the
    query was sane when it was asked. Three things produced empties that
    were neither - a variant anchored on "Only", exactMatch=true stripping
    every loosened match, and the 09-21 quota wall - and the cache then
    served each of them for a week without asking again. A re-price meant
    to recover from those was handed the same empties back in ten seconds.
    Deleting them costs exactly one re-ask per query; full answers, which
    are the cache doing its job, are left alone.
    """
    from ..database import SessionLocal
    from .. import models
    db = None
    try:
        db = SessionLocal()
        n = (db.query(models.CompCache).filter(*_empty_sold_cache_filter())
               .delete(synchronize_session=False))
        db.commit()
        _cache.clear()          # the in-process hop holds the same empties
        return n
    except Exception as exc:  # noqa: BLE001
        logger.warning("Comp cache purge failed: %s", exc)
        return 0
    finally:
        if db is not None:
            db.close()


def cache_stats() -> dict:
    total = _db_cache_stats["hit"] + _db_cache_stats["miss"]
    return {**_db_cache_stats,
            "hit_rate": round(_db_cache_stats["hit"] / total, 3) if total else None}


def _soldcomps_lookup(query: str, count: int = 120) -> list[tuple[float, str]]:
    """SoldComps API — real sold prices over the last 90 days.

    Paced, cached and retried, because a 429 here is not a harmless miss:
    an empty result sends the lot to eBay active listings, so being rate
    limited quietly downgrades a sold-price estimate to an asking-price one.
    """
    if not SOLDCOMPS_API_KEY:
        # Once per process, not per variant: a persistent misconfig would
        # otherwise write four rows per lot forever. One row is the signal -
        # Railway services carry separate variable sets, so a key present
        # on the backend says nothing about the worker that actually calls.
        global _no_key_noted
        if not _no_key_noted:
            _no_key_noted = True
            _note_response(query, None, note="no SOLDCOMPS_API_KEY in this process")
        return []
    key = f"{query}|{count}"
    cached = _cache_get(key)
    if cached is not None:
        _usage_add(cached=1)
        return cached
    # Durable hop: survives restarts and spans jobs, so a re-price inside
    # the TTL asks the API almost nothing.
    cached = _db_cache_get(key, "soldcomps")
    if cached is not None:
        _usage_add(cached=1)
        _cache_put(key, cached)
        if not cached:
            # An empty answer served from cache is the one hop that can hide
            # an outage for a week: the API is never asked, so nothing above
            # records anything, and a re-price to "check" comes back empty
            # in ten seconds looking exactly like a genuine miss. Only
            # empties are noted - full answers are the cache working.
            _note_response(query, None, items=0, parsed=0,
                           note="durable cache served an empty answer; API not asked")
        return cached
    if _breaker_open():
        return []

    last_status = None
    for attempt in range(SOLDCOMPS_MAX_RETRIES):
        _throttle.wait()
        # Timed from here, after the throttle: queueing behind our own rate
        # limit is not the API being slow.
        sent = time.perf_counter()
        try:
            with httpx.Client(timeout=httpx.Timeout(
                    SOLDCOMPS_TIMEOUT_SECONDS,
                    connect=_CONNECT_TIMEOUT_SECONDS)) as client:
                r = client.get(
                    "https://api.sold-comps.com/v1/scrape",
                    headers={"Authorization": f"Bearer {SOLDCOMPS_API_KEY}"},
                    params={
                        "keyword": query, "count": min(max(count, 1), 240),
                        # Their spec bounds the window with soldAfter
                        # (YYYY-MM-DD). daysToScrape, sent here for months,
                        # is a body field of their bulk-job endpoint and
                        # means nothing on this one.
                        "soldAfter": (datetime.now(timezone.utc)
                                      - timedelta(days=SOLDCOMPS_WINDOW_DAYS)
                                      ).strftime("%Y-%m-%d"),
                        # exactMatch=true, their default, strips eBay's
                        # "results matching fewer words" - which for a long
                        # enriched title is all of them. The app runs five
                        # relevance filters and an IQR trim on whatever
                        # comes back, so it wants volume; their docs say
                        # that is exactly when to set this false.
                        "exactMatch": "false",
                    },
                )
        except Exception as exc:  # noqa: BLE001
            took = (time.perf_counter() - sent) * 1000
            _usage_add(calls=1, http_ms=took)
            logger.warning("SoldComps failed for %r: %s", query, exc)
            _note_response(query, None, note=f"{type(exc).__name__}: {exc}"[:120],
                           duration_ms=took)
            if isinstance(exc, httpx.TimeoutException):
                _note_timeout()
            return []

        took = (time.perf_counter() - sent) * 1000
        _usage_add(calls=1, http_ms=took)
        last_status = r.status_code
        if r.status_code == 429:
            wait = _retry_after_seconds(r, attempt)
            # A long Retry-After is not "slow down", it's "you're out". The
            # first call from a cold container came back 429 with ~30s, which
            # no amount of pacing can fix — the plan's quota is spent.
            # Retrying that costs a minute of worker time per query variant
            # and cannot succeed, so stop asking and let the caller fall
            # through to active listings immediately.
            if wait >= _QUOTA_WALL_SECONDS:
                _open_breaker(reason=f"Retry-After {wait:.0f}s — quota, not pace")
                _note_response(query, 429, note=f"quota wall, retry-after {wait:.0f}s",
                               duration_ms=took)
                return []
            _note_429()
            if attempt < SOLDCOMPS_MAX_RETRIES - 1 and not _breaker_open():
                time.sleep(wait)
                continue
            logger.warning("SoldComps rate-limited on %r, giving up after %d "
                           "attempts", query, attempt + 1)
            _note_response(query, 429, note=f"gave up after {attempt + 1} attempts",
                           duration_ms=took)
            return []
        if r.status_code != 200:
            logger.warning("SoldComps HTTP %s for %r", r.status_code, query)
            _note_response(query, r.status_code, duration_ms=took)
            return []

        _note_ok()
        body = r.json() or {}
        items = body.get("items") or []
        out = []
        for item in items:
            raw = str(item.get("soldPrice") or "").replace("$", "").replace(",", "")
            try:
                p = float(raw)
            except ValueError:
                continue
            if _PRICE_MIN < p < _PRICE_MAX:
                # Full records, not bare prices: the comps ARE the evidence,
                # and showing them is what saves the user a manual re-search.
                # url/date field names are defensive — the API's item shape
                # isn't contractual, and a missing link is just an unlinked row.
                out.append({"price": p, "title": item.get("title") or "",
                            "url": item.get("link") or item.get("url")
                                   or item.get("itemUrl"),
                            # endedAt is the name SoldComps documents; the
                            # others were guesses that never matched.
                            "date": item.get("endedAt") or item.get("soldDate")
                                    or item.get("dateSold") or item.get("date"),
                            "kind": "sold",
                            **shipping_of(item), **listing_extras(item)})
        _note_response(query, 200, total_items=body.get("totalItems"),
                       items=len(items), parsed=len(out),
                       note=_photo_note(items), duration_ms=took)
        # Cached even when empty: "nothing sold matching this" is an answer,
        # and re-asking it per variant is what built the burst.
        _cache_put(key, out)
        _db_cache_put(key, "soldcomps", out)
        return out

    logger.warning("SoldComps gave up on %r (last status %s)", query, last_status)
    return []

# Words at the end of a title that describe the item rather than name it.
_ITEM_SKIP = frozenset({
    "sz", "size", "adj", "adjustable", "set", "pair", "lot", "duo", "vintage", "vtg",
    "signed", "new", "used", "nib", "nwt", "box", "inch", "inches", "with", "and", "the",
    "for", "only", "black", "white", "blue", "red", "green", "yellow", "pink", "purple",
    "orange", "brown", "gray", "grey", "silver", "gold", "clear", "tan", "navy", "beige",
    "multi", "multicolor", "small", "medium", "large", "xl", "xxl", "mens", "womens",
    "kids", "pack", "pcs", "piece"})
# The same item, as sellers word it.
_ITEM_SYNONYMS = [{"brooch", "pin"}, {"necklace", "pendant", "chain", "choker", "lariat"},
                  {"earrings", "earring", "studs", "hoops"}, {"cuff", "bracelet", "bangle"},
                  {"buckle", "belt"}, {"ring", "band"}, {"fetish", "carving", "figurine"}]
_WORD_RE = re.compile(r"[a-z][a-z'-]*")


def item_words(title: str) -> list[str]:
    """The last three words of a title that could name the item - skipping
    sizes, colors and qualifiers. Three, not one: HiBid cuts titles at about
    50 characters, so the last word is often a fragment ("Walk-Th")."""
    out = []
    for w in reversed(_WORD_RE.findall((title or "").lower())):
        w = re.sub(r"[-']", "", w)
        if len(w) >= 3 and w not in _ITEM_SKIP:
            out.append(w)
            if len(out) == 3:
                break
    return out


def _names(word: str, words: set[str]) -> bool:
    group = next((g for g in _ITEM_SYNONYMS if word in g), {word})
    for n in group:
        stem = n[:5] if len(n) > 5 else n.rstrip("s")
        if any(w.startswith(stem) for w in words):
            return True
    return False


def comps_name_item(title: str, comps: list[dict]) -> bool:
    """Does at least one comp name the item? A shortened search keeps the
    item noun, but the relevance check only counts shared words, so a set can
    pass on words alone and be a different thing entirely: a "Soft Tissue
    System Thoracic Pivot" priced off dental lasers, a Zuni bat carving off
    MacBook Pros ("16-inch", "Max"), a brooch off cuffs, yard signs off
    sapphires (2026-11-27; 24 of 1,449 priced lots). When not one comp names
    it - or a synonym - the set is rejected and pricing tries its next
    wording. One stray comp in a good set is left to the other filters."""
    nouns = item_words(title)
    if not nouns:
        return True
    for c in comps:
        words = {re.sub(r"[-']", "", w) for w in _WORD_RE.findall((c.get("title") or "").lower())}
        if any(_names(n, words) for n in nouns):
            return True
    return False


def active_matches(title: str, query: str, listing_title: str) -> bool:
    """Is an active eBay listing the same item as the lot? The relevance
    checks the active-listing fallback prices with, shared with the
    sell-through count (services/sell_through) so the two never drift."""
    return (_relevant(query, listing_title) and _quantity_match(title, listing_title)
            and _model_match(title, listing_title)
            and _stone_match(title, listing_title)
            and _motif_match(title, listing_title)
            and _era_match(title, listing_title)
            and _audience_match(title, listing_title)
            and _promo_match(title, listing_title)
            and funko.comp_fits(title, listing_title)
            and coins.comp_fits(title, listing_title))


def _active_lookup(query: str) -> list[dict]:
    """eBay Browse active fixed-price listings — the always-available fallback."""
    out = []
    for item in ebay.search_active(query, limit=20):
        try:
            p = float((item.get("price") or {}).get("value") or 0)
        except (ValueError, TypeError):
            continue
        if p > _PRICE_MIN:
            out.append({"price": p, "title": item.get("title") or "",
                        "url": item.get("itemWebUrl"), "date": None,
                        "kind": "asking"})
    return out


# ------------------------------------------------------------------ main entry

def lookup_comps(title: str, made_of: dict | None = None) -> dict:
    """Estimate resale value for one lot title.

    Returns {est_resale, price_low, price_high, comp_count, price_source} —
    est_resale is None when nothing priced.

    made_of is jewelry.assess() of the whole listing: a brass ring isn't priced
    by gold ones. Left out, the title alone is read.
    """
    result = {"est_resale": None, "price_low": None, "price_high": None,
              "comp_count": 0, "price_source": None, "comps": []}
    # Boilerplate rows can't be priced, only mispriced: searching "More Lots
    # Loading" once matched a motorcycle part and a stamp album into $474.19.
    if is_placeholder_title(title):
        return result
    variants = query_variants(title)
    if not variants:
        return result
    made_of = made_of or jewelry.assess(title)

    best_partial: Optional[tuple] = None
    for query in variants:
        comps = _soldcomps_lookup(query)
        source = "sold (SoldComps)"
        if not comps:
            continue
        comps = [c for c in comps
                 if _relevant(query, c["title"]) and _quantity_match(title, c["title"])
                 and _model_match(query, c["title"])
                 # The lot's title, not the query: the short wordings drop the
                 # stone, and diamond rings priced an emerald one.
                 and _stone_match(title, c["title"])
                 and jewelry.comp_fits(made_of, c["title"], title)
                 and _motif_match(title, c["title"])
                 and _era_match(title, c["title"])
                 and _audience_match(title, c["title"])
                 and _promo_match(title, c["title"])
                 and funko.comp_fits(title, c["title"])
                 and coins.comp_fits(title, c["title"])]
        if comps and not comps_name_item(title, comps):
            continue                    # another item that shares the words
        kept = _iqr_records(comps)
        if len(kept) >= _MIN_FULL_COMPS:
            # The wording that found them: the sell-through count searches
            # active listings with the same words, or it counts a different
            # item (services/sell_through).
            result["comp_query"] = query
            return _finalize(title, kept, source, result)
        if kept and best_partial is None:
            best_partial = (kept, f"sold (thin comps · {query})", query)

    if best_partial:
        result["comp_query"] = best_partial[2]
        return _finalize(title, best_partial[0], best_partial[1], result)

    # Active-listing fallback. Walk the variants MOST-SPECIFIC first (same
    # order as the sold-comps loop above) and take the first query with
    # enough agreeing listings: precision first, breadth only as needed.
    # Pricing off a single surviving comp is pricing off an anecdote, and on
    # dispersed markets (antique art, collectibles) that lone listing is
    # often the outlier that makes a $100 item look like a $600 one.
    best = None
    for query in variants:
        comps = _active_lookup(query)
        comps = [c for c in comps if active_matches(title, query, c["title"])
                 and jewelry.comp_fits(made_of, c["title"], title)]
        if comps and not comps_name_item(title, comps):
            continue
        kept = _iqr_records(comps)
        if not kept:
            continue
        if len(kept) >= _MIN_FULL_COMPS:
            return _finalize(title, kept, "active (eBay)", result,
                             realization=ACTIVE_REALIZATION)
        if best is None or len(kept) > len(best):
            best = kept
    if best:
        return _finalize(title, best, "active (eBay)", result,
                         realization=ACTIVE_REALIZATION)
    return result


# How many comp records survive into the enrichment row. Enough to judge
# the evidence at a glance; the row is display data, not an archive.
_COMPS_STORED = 15


def _finalize(title: str, comps: list[dict], source: str, result: dict,
              realization: float = 1.0) -> dict:
    prices = [c["price"] for c in comps]
    median = round(statistics.median(prices), 2)
    if len(prices) >= 4:
        q1, _, q3 = statistics.quantiles(prices, n=4)
        low, high = round(q1, 2), round(q3, 2)
    else:
        low, high = round(min(prices), 2), round(max(prices), 2)

    # Variance-contamination cap: a wild spread means the comps mix products.
    # NOS/sealed titles are exempt — they legitimately sit at the high end.
    if len(prices) >= 5 and low > 0 and high / low > 3.0 and not _NOS_RE.search(title):
        spread = high / low
        cap_mult = 2.5 if spread <= 5 else (1.5 if spread <= 10 else 1.0)
        median = min(median, round(cap_mult * low, 2))
        source += " (variance-capped)"

    # Generic-title single-comp ceiling: one pricey comp + vague title = bad match
    if len(prices) == 1 and median > 100 and not _SPECIFIC_RE.search(title):
        median = low
        source += " (generic-title single-comp)"

    if realization != 1.0:
        median = round(median * realization, 2)
        low = round(low * realization, 2)
        high = round(high * realization, 2)
        source += f" ×{realization:g} asking→sold"

    # The stored comps are RAW observations — no realization scaling, no
    # variance caps. est_resale is the conclusion; these are the evidence,
    # and evidence that's been adjusted to match the conclusion proves
    # nothing. price_source records every adjustment applied.
    result.update(est_resale=median, price_low=min(low, median),
                  price_high=max(high, median), comp_count=len(prices),
                  price_source=source,
                  comps=[{"price": round(c["price"], 2),
                          "title": (c["title"] or "")[:120],
                          "url": c.get("url"), "date": c.get("date"),
                          "kind": c.get("kind", "sold"),
                          "ship": c.get("ship"), "ship_cost": c.get("ship_cost"),
                          "image": c.get("image"), "offer": c.get("offer")}
                         for c in sorted(comps, key=lambda c: -c["price"])
                         [:_COMPS_STORED]])
    return result
