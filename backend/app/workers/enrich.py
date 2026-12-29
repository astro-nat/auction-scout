"""
Enrichment worker — the full per-lot pipeline.

This is the ONLY file in the backend that imports the Anthropic SDK. Keeping the
AI call isolated here — rather than in a route handler — is what makes it safe for
this call to be slow or occasionally fail without taking the API down with it.

Pipeline per lot (cheapest signal first):
  1. BOLO match      — deterministic regex over the curated brand files. Free, instant.
  2. AI title/verdict — Claude text pass when the description carries signal;
                        Claude vision on the thumbnail otherwise. Produces an
                        eBay-searchable title + a condition verdict.
  3. Comps            — SoldComps / eBay Browse via services.pricing. Free-ish.
  4. ROI              — pure math via services.financials.

These workers run via FastAPI BackgroundTasks (see routers/enrichment.py), which
die with the process — so everything long-running leaves its plan in the DB and
survives a deploy: batch runs (run_reprice, run_ship_analysis) persist a jobs-table
row holding their id list and a `current` checkpoint, and per-lot work rides the
'queued' status on the enrichment table. workers/resume.py picks all of it back up
at startup.
"""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
import re
import base64
import logging
from datetime import datetime, timedelta, timezone

import anthropic
import httpx
from sqlalchemy import and_, func, or_
from sqlalchemy import exc as sa_exc
from sqlalchemy.orm import Session, joinedload
from sqlalchemy.orm import exc as orm_exc

from ..database import SessionLocal
from .. import models, config
from ..services import financials, gemini, hibid, jobs, price_log, pricing
from ..services import funko, shipping
from ..services import twins
from ..services import jewelry, luxury, metal
from ..services import weight
from ..services import mailer
from ..services import gold_rules
from ..services import photo_check
from ..services import sell_through
from ..services import settings as settings_store
from ..services.bolo import BoloMatcher
from ..services.hibid import classify_logistics
from ..services.timing import timed
from ..services import open_state

logger = logging.getLogger(__name__)

client = anthropic.Anthropic()  # reads ANTHROPIC_API_KEY from env
MODEL = "claude-haiku-4-5"      # cheap + fast; per-lot cost matters at 800 lots/auction

bolo_matcher = BoloMatcher()    # hot-reloads its JSON files on mtime change

MAX_ATTEMPTS = 2
MIN_DESC_FOR_TEXT_PASS = 80     # below this the description carries no signal

# What it actually costs YOU to move one item, by logistics tier.
#
# Outbound postage is NOT in here: listings use eBay calculated shipping, so
# the buyer pays the carrier. What the seller still eats is (a) packing
# materials and (b) eBay's final-value fee, which is charged on the shipping
# the buyer paid as well as on the item. So each tier is roughly:
#     EASY    ~$2 mailer/small box  + 15% of ~$9  postage  = $3.50
#     NEUTRAL ~$4 box and fill      + 15% of ~$16 postage  = $6.50
#     HARD    ~$12 heavy/fragile    + 15% of ~$60 postage  = $21.00
#
# The old table was $15/$25/$60 and sat on top of a separate $15 "packing
# buffer" — $30 of flat overhead on an EASY item, which was 91% of the
# median lot's all-in cost and swamped everything the ROI was meant to show.
LOGISTICS_COST = {"EASY": 3.50, "NEUTRAL": 6.50, "HARD": 21.00}

# The least a gold mine must clear if won at the max bid ("add the $10
# minimum", 2026-10-03), the heaviest lot worth buying ("I don't want to buy
# anything that's over 10 lb", 2026-10-28), the mailer it must fit and the
# two-comp evidence bar are the user's switches now: services/gold_rules.

# Share of melt value used as the resale floor: about what a refiner pays.
MELT_FLOOR_SHARE = float(os.environ.get("MELT_FLOOR_SHARE", "0.9"))

# The audit sweep promotes thin-evidence lots (no comps, value from the
# itemized vision pass) when at least this much profit is on the table —
# a half-cent audit isn't worth spending on a $4 pile.
PROMOTE_MIN_PROFIT = float(os.environ.get("PROMOTE_MIN_PROFIT", "15"))

# Getting the lot FROM the auction house is a separate, real cost that the
# model ignored entirely — ship_cost_estimate was read off each auction's
# terms page and then never used by anything. It's zero when you drive out
# and collect the lot yourself.
#
# The auction quotes a typical small-item rate, so scale it by how bulky
# this particular lot is.
INBOUND_TIER_MULT = {"EASY": 1.0, "NEUTRAL": 1.5, "HARD": 4.0}
# Used when an auction ships but its terms haven't been read yet.
DEFAULT_INBOUND_SHIP = 15.0
# A HARD lot doesn't go in a box. Scaling the house's small-parcel quote
# can't reach what a pallet costs — 4x a $12 quote is $48, against $150-400
# of real LTL freight — and the gap manufactured gold mines: the Pearland
# industrial audit had 52 of its 62 golds on HARD lots costed at $21,
# including a ceiling-mounted air purification station.
#
# It is a stand-in for not knowing, NOT a verdict about freight. When the
# house's own terms say what an oversized lot costs, that figure wins: a
# floor that overrides a real quote makes reading the terms pointless for
# exactly the lots where shipping decides the deal.
#
# Only bites when the lot actually ships; local pickup still costs nothing.
FREIGHT_FLOOR = {"HARD": float(os.environ.get("HARD_FREIGHT_FLOOR", "150"))}


def _house_freight(auction, small_parcel: float):
    """What this house says an oversized lot costs, when it says anything.

    None when the terms were silent - and also when the figure cannot be what
    it claims to be. Freight cannot cost less than a shoebox from the same
    house, so a number under the small-parcel rate is a misread rather than a
    bargain. That test is the house's own quote against itself instead of
    another invented threshold, and a misread slipping under it is exactly
    what manufactures a gold mine out of a pallet.
    """
    quoted = getattr(auction, "ship_freight_estimate", None) if auction else None
    if not quoted:
        return None
    q = float(quoted)
    return q if q >= small_parcel else None


_RED_FLAG_RE = re.compile(r"broken|damaged|for parts|untested|unknown condition", re.IGNORECASE)


def _inbound_shipping(lot: models.Lot) -> float:
    """What the auction house charges to get this lot to you.

    Per-lot rather than per-shipment: winning five lots from one auction
    usually combines into one box, so this is conservative by design — it
    prices each lot as if you bought only that one.
    """
    auction = lot.auction
    from ..services.pickup import will_pick_up
    if will_pick_up(auction):
        return 0.0          # within reach and pickup offered: you collect it
    source = (lot.source or (auction.source if auction else None) or "").lower()
    if "pickup" in source and not getattr(auction, "ship_only", None):
        return 0.0          # local pickup — you collect it, nothing to pay
    tier = lot.logistics_ease or "NEUTRAL"
    quoted = getattr(auction, "ship_cost_estimate", None) if auction else None
    base = float(quoted) if quoted else DEFAULT_INBOUND_SHIP
    if tier == "HARD":
        # A real freight quote beats both the multiplier and the floor, and
        # takes no tier multiple: it is already the oversized price.
        freight = _house_freight(auction, base)
        if freight is not None:
            return round(freight, 2)
    scaled = base * INBOUND_TIER_MULT.get(tier, 1.5)
    return round(max(scaled, FREIGHT_FLOOR.get(tier, 0.0)), 2)

# When itemized inspection finds no comps for an item, the model's own
# sold-price estimate (from the same vision call) fills the gap — discounted,
# because model guesses skew optimistic vs. real sold data. env-tunable like
# ACTIVE_REALIZATION in services/pricing.py.
AI_ESTIMATE_REALIZATION = float(os.environ.get("AI_ESTIMATE_REALIZATION", "0.8"))

# Keeper items past the biggest one sell at a discount when a lot is parted
# out: every extra item is another photo, another listing, another parcel.
# Applied to the sum of the smaller keepers; the headline item keeps full
# value. ("Misc Christmas decor" summed 12 items at full price to $188.)
PARTOUT_REALIZATION = float(os.environ.get("PARTOUT_REALIZATION", "0.6"))

# Grade lots as if they'll hammer for at least this much. Auctions open at
# $0-1, and a real resale divided by a $1 bid manufactures 900% ROIs that
# sort to the top while meaning nothing — nothing worth grading hammers
# under a few dollars.
MIN_ASSUMED_BID = float(os.environ.get("MIN_ASSUMED_BID", "5"))

# A weak-evidence resale value may not exceed this fraction of the house's
# own LOW estimate. Estimates are marketing, but a house rarely lowballs its
# own consignment — the low end works as a ceiling. Strong sold comps and
# retail-in-title stand as-is: real data beats the house's guess.
ESTIMATE_REALIZATION = float(os.environ.get("ESTIMATE_REALIZATION", "0.8"))


def _apply_estimate_cap(lot: models.Lot, e: models.Enrichment) -> None:
    """Clamp resale values against the house's own estimate range.

    Weak evidence (asking prices, AI estimates, <3 sold comps) may not
    exceed ESTIMATE_REALIZATION × the LOW end. Strong sold comps may roam
    the whole range but not past the HIGH end — a specialist house knows
    its consignment, and comps blowing past its own ceiling means the
    search matched something better than what's in the case (a $100-200
    pendant "worth" $300+ came from exactly that). Retail-in-title and
    hand-set prices are untouchable. Runs before _apply_roi wherever
    est_resale is set."""
    low = getattr(lot, "estimate_low", None)
    if not low or not e.est_resale:
        return
    src = e.price_source or ""
    if src.startswith("retail $") or "est_resale" in set(e.user_overrides or []):
        return
    strong = ("sold" in src.lower() and "active" not in src.lower()
              and (e.comp_count or 0) >= 3)
    high = getattr(lot, "estimate_high", None) or low
    cap = (float(high) if strong
           else round(float(low) * ESTIMATE_REALIZATION, 2))
    if float(e.est_resale) <= cap:
        return
    price_log.record(lot.id, float(e.est_resale), method="comps",
                     price_source=src, comp_count=e.comp_count,
                     chosen=False, rejected=True,
                     note=f"above house cap ${cap:g}, capped")
    e.est_resale = cap
    e.price_source = (src + (f" → capped at house-high ${float(high):g}" if strong
                             else f" → capped at {ESTIMATE_REALIZATION:g}× "
                                  f"house-low ${float(low):g}"))


# Every fresh GOLD MINE gets a second-opinion AI audit before it's allowed
# to stand — a GOLD MINE is the app telling you to spend money, and the
# audits kept finding golds built on the wrong comps entirely (costume
# jewelry priced as fine, one item carrying a pile's total). Roughly half a
# cent per gold with the photo. "0"/"false" disables.
GOLD_CHECK = os.environ.get("GOLD_CHECK", "1").lower() not in ("0", "false", "off")


# Titles that describe a PILE, not a product. These route to the itemized
# vision pass instead of the single-item enrich: comping "Lot of Assorted
# Kitchen Items" as one product is meaningless, while inspect identifies
# and prices each thing it can see. Deliberately narrow — "set" and "pair"
# are excluded because a flatware set or a pair of lamps is usually one
# sellable unit, not a pile.
_MULTI_ITEM_RE = re.compile(
    r"\b(lots?|bundles?|assorted|miscellaneous|misc\.?"
    r"|(?:box|bag|tote|crate|tray|group|grouping|collection|mix)\s+of)\b",
    re.IGNORECASE)


# A pre-inspection price this many times the counted total of a multi-item
# lot is taken as evidence the comps described a bigger lot. Ten loose DVDs
# at $2 each kept $44 from bulk-lot comps: 11x. A factor of three leaves
# room for the count to be conservative (filler is realized at 20%) without
# letting a wrong-size comp set stand.
COUNTED_TOTAL_MAX_RATIO = float(os.environ.get("COUNTED_TOTAL_MAX_RATIO", "3"))


# A container named together with its contents is a pile too, and none of
# the words above appear in it. "Zippered CD Storage Case With Music CDs"
# was priced $8 as an empty organiser while the case was full of discs.
# What keeps this narrow is requiring the contents to be PLURAL: "Guitar
# Case with Strap" and "Pelican Case with Foam" are one sellable unit with
# a part, not a container of things.
_CONTAINER_RE = re.compile(
    r"\b(?:\w*box|\w*case|bin|tote|crate|binder|drawer|shelf|rack|tray|bag"
    r"|basket|folder|album|sleeve|holder|organi[sz]er|cabinet|chest"
    r"|footlocker|container|carrier)\b"
    r"\s+(?:full\s+of|filled\s+with|containing|w/|with|of)\s+"
    r"([\w'\- ,]{0,40})",
    re.IGNORECASE)

# Plurals that are part OF the container rather than things in it. A case
# with wheels is still an empty case.
_CONTAINER_PARTS = {
    "wheels", "casters", "handles", "straps", "keys", "locks", "latches",
    "clasps", "hinges", "dividers", "inserts", "compartments", "pockets",
    "sleeves", "trays", "shelves", "drawers", "legs", "feet", "lids",
    "zippers", "buckles", "clips", "hooks", "holes", "tabs", "labels",
}

# Words ending in s that are not plurals of anything.
_NOT_PLURAL = {
    "is", "was", "has", "as", "this", "its", "his", "us", "yes", "plus",
    "minus", "various", "lens", "bus", "gas", "plexiglass",
}


def _names_contents(tail: str) -> bool:
    """True when the words after a container name a plural of things inside."""
    for word in tail.split()[:4]:
        w = re.sub(r"[^\w']", "", word).lower()
        if not w or w in _CONTAINER_PARTS or w in _NOT_PLURAL:
            continue
        if w.endswith("s") and not w.endswith("ss"):
            return True
    return False


def looks_multi_item(title: str) -> bool:
    t = title or ""
    if _MULTI_ITEM_RE.search(t):
        return True
    m = _CONTAINER_RE.search(t)
    return bool(m) and _names_contents(m.group(1))


def _sane_estimate(v) -> float | None:
    """The model's est_value, if it's a usable number. Rejects junk (strings,
    negatives, zero) and absurd guesses that would poison the lot total."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    if not (0 < float(v) <= 5000):
        return None
    return float(v)


# Comps mostly describe working/complete examples — often brand new. What the
# AI saw in the photo has to move the number, or a broken unit inherits a
# working unit's price.
CONDITION_MULTIPLIER = {
    "broken, damaged, or for parts": 0.25,
    "untested or unknown condition": 0.70,
    "normal wear and tear": 1.00,
    "mint condition or working perfectly": 1.00,
}

TEXT_PROMPT = """You are enriching a resale-auction lot for a reseller.
From the title and description, produce:
- enriched_title: the most specific eBay-searchable title (brand, model, era, product type; under 80 chars; no fluff or condition words). For apparel/shoes, ALWAYS carry the audience and size when stated (kids/youth/toddler/boys/girls/men's/women's, size) — a kids Nike hoodie priced against adult listings is a wrong price.
- verdict: exactly one of "broken, damaged, or for parts" | "untested or unknown condition" | "mint condition or working perfectly" | "normal wear and tear"
- confident: true only if brand AND specific product type are identifiable
- notes: one sentence of resale-relevant context
- ship: how hard this item is to ship, exactly one of "EASY" (fits a padded mailer or small box: clothing, media, jewelry, small electronics) | "NEUTRAL" (normal parcel) | "HARD" (furniture, appliances, oversized/freight, or pickup-only)
- weight_lb: your best estimate of the item's shipping weight in pounds, as a number

Title: {title}
Description: {description}

Return ONLY valid JSON: {{"enriched_title": string, "verdict": string, "confident": boolean, "notes": string, "ship": string, "weight_lb": number}}
"""

SHIPPING_PROMPT = """You are helping an auction reseller decide whether it's worth having items shipped from this auction house.
Read the auction's shipping info and terms below and work out what shipping actually costs the buyer.

Shipping info:
{ship_text}

Terms and conditions (may repeat or contradict the shipping info — the more specific fee schedule wins):
{terms_text}

Produce:
- ships: true if the auctioneer or a third party will ship, false if pickup-only, null if the text doesn't say
- cost_estimate: your rough TOTAL cost in USD to ship one typical small-to-medium item (a shoebox-sized package): carrier postage + any handling/packing/per-item/flat fees mentioned. Use mid-range carrier rates (~$10-15 postage for such a package) when the text only gives fees on top. null ONLY when ships is false or null — if shipping exists but the fees are vague or "determined after packing", still commit to your best mid-range guess rather than null.
- freight_estimate: rough TOTAL cost in USD to get ONE oversized item (furniture, an appliance, anything going on a pallet rather than in a parcel) to a buyer's address: crating/palletizing + LTL freight + any fees. Answer ONLY from what the text actually says about large, oversized, freight or palletized items. null when the text says nothing about them, when large items are pickup-only, or when you would be guessing a general freight rate from nothing - a wrong number here is worse than no number, because no number falls back to a deliberately conservative default.
- summary: one plain-English sentence a reseller can act on, e.g. "Ships in-house: $5/item handling + carrier rate, so roughly $18 for a small box" or "Third-party UPS Store — expect $25+ minimum" or "Pickup only, no shipping"
- ships_to_us: the buyer is in the United States. true if the text says items can be shipped to a US address (or to international / worldwide destinations), false if shipping is limited to Canada or domestic addresses or the text rules out international shipping, null if the text does not say. A US-based house that ships at all is true.

Return ONLY valid JSON: {{"ships": boolean or null, "cost_estimate": number or null, "freight_estimate": number or null, "summary": string, "ships_to_us": boolean or null}}
"""

VISION_PROMPT = """Identify this auction lot from its photo for an eBay search.
Produce the most specific searchable title you can (brand, model, material, era, product type; under 80 chars).
For apparel/shoes, ALWAYS carry the audience and size when the photo, tags, listing title, or description show it (kids/youth/toddler/boys/girls/men's/women's, size) — a kids item priced against adult listings is a wrong price.
A vintage/unbranded item is still confident if you can name 3+ visual specifics (material + color/pattern + form + era).
Mixed/bundled lots are never confident.

Original listing title: {title}
Listing description (may be empty): {description}

Weigh the words and the photo by what each can actually show:
- WHAT IT IS: the photo leads. Descriptions are often generic or boilerplate.
  Take model numbers, sizes, counts and brands from the words when they give them.
- WHAT CONDITION IT IS IN: the words lead. "No hard drive", "no power cord",
  "missing parts", "untested", "as-is", "for parts", "cracked", "no key",
  "sold as found" are disclosures about things a photo CANNOT show - an absent
  internal part, a motor nobody plugged in. A tidy photo never overrides them.
  Grade the lot by the worst thing the words or the photos disclose, and say in
  notes which one it came from.
{photo_note}

Return ONLY valid JSON: {{"enriched_title": string, "verdict": string, "confident": boolean, "notes": string, "ship": string, "weight_lb": number}}
verdict must be exactly one of "broken, damaged, or for parts" | "untested or unknown condition" | "mint condition or working perfectly" | "normal wear and tear"
ship judges how hard the pictured item is to ship: exactly one of "EASY" (fits a padded mailer or small box) | "NEUTRAL" (normal parcel) | "HARD" (furniture, appliance, oversized/freight)
weight_lb is your best estimate of the pictured item's shipping weight in pounds, as a number
"""


def _parse_json_response(text: str) -> dict:
    """Models wrap JSON in ```fences or append commentary despite being told not
    to. Parse the first JSON object in the text and ignore everything around it."""
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else text[3:]
        text = text.removesuffix("```").strip()
    start = text.find("{")
    if start == -1:
        raise ValueError(f"no JSON object in response: {text[:120]!r}")
    obj, _ = json.JSONDecoder().raw_decode(text[start:])
    return obj


def _mark_ai_ship(e: models.Enrichment) -> None:
    """Record that the AI (not the import-time title regex) set this lot's
    ship tier, by riding the user_overrides JSON list with a sentinel. The
    reprice pass reclassifies regex-set tiers with current rules but must
    never clobber an AI judgment; the sentinel is how it tells them apart.
    ("logistics_ease" itself in the list means the USER set it — that blocks
    both the AI and the reprice.)"""
    marks = set(e.user_overrides or [])
    if "logistics_ease_ai" not in marks:
        e.user_overrides = sorted(marks | {"logistics_ease_ai"})


def _take_ai_weight(e: models.Enrichment, value) -> None:
    """The AI saw the item: its weight replaces the item-type guess, and the
    grade never overwrites it (weight_source "ai")."""
    lb = weight.from_ai(value)
    if lb is not None:
        e.weight_lb, e.weight_source = lb, "ai"


# A gold mine's sell-through rate is checked at most this often: two
# SoldComps requests a time, and how fast a thing sells moves slowly.
STR_RECHECK_DAYS = float(os.environ.get("STR_RECHECK_DAYS", "7"))


def _str_due(e: models.Enrichment) -> bool:
    if e.roi_status != "GOLD MINE":
        return False
    # A reading from an older method is wrong, not just old: redo it.
    if e.str_checked_at is None or e.str_method != sell_through.METHOD:
        return True
    age = datetime.now(timezone.utc).replace(tzinfo=None) - e.str_checked_at
    return age.total_seconds() > STR_RECHECK_DAYS * 86400


def _check_str(db: Session, lot: models.Lot, e: models.Enrichment) -> bool:
    """Sell-through rate for a gold mine (the user's call, 2026-11-10:
    gold mines only, shown not gated): its own relevant sold comps against
    eBay's matching active listings (services/sell_through). A lot not
    priced from sold listings is marked checked with no figure; an eBay
    failure leaves it due, so the next pass retries. Returns whether it
    saved a result."""
    if not _str_due(e):
        return False
    title = e.enriched_title or pricing.title_without_retail_prefix(lot.title or "")
    sold = sell_through.sold_side(e.comp_count, e.comps)
    active = (sell_through.listed_side(title, e.comp_query, e.comps)
              if sold is not None else None)
    if sold is not None and active is None:
        return False                    # eBay couldn't be asked: try again later
    e.str_sold, e.str_active = sold, active
    e.str_pct = sell_through.rate(sold, active) if sold is not None else None
    e.str_method = sell_through.METHOD
    e.str_checked_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.commit()
    return True


def _set_comps(e: models.Enrichment, comps: list | None) -> None:
    """Replace the comps. The photo check judged the old ones, so it goes
    with them - unless the lookup came back with the same sales (it is
    cached for days), where paying to look again would learn nothing."""
    def sales(rows):
        return sorted(str((c.get("image"), c.get("price"))) for c in rows or []
                      if isinstance(c, dict))
    if sales(e.comps) != sales(comps):
        e.photo_check = e.photo_check_note = e.photo_labels = None
    e.comps = comps


def _photo_due(e: models.Enrichment) -> bool:
    return bool(photo_check.ENABLED and e.roi_status == "GOLD MINE"
                and not e.photo_check and photo_check.pick(e.comps, e.est_resale))


def _check_photos(db: Session, lot: models.Lot, e: models.Enrichment) -> bool:
    """Compare a gold mine's photos with its sold comps' (the user's call,
    2026-12-29: gold mines only, shown not gated). A failure leaves it due.
    Returns whether it saved a result."""
    if not _photo_due(e):
        return False
    comps, value = e.comps, e.est_resale
    chosen = photo_check.pick(comps, value)
    title, description = lot.title or "", lot.description or ""
    urls = lot_image_urls(lot, photo_check.LOT_PHOTOS)
    # House rule: never hold a transaction across the network.
    db.commit()
    lot_photos = _download_images(urls)
    if not lot_photos:
        return False
    with ThreadPoolExecutor(max_workers=4) as pool:
        photos = list(pool.map(
            lambda c: _download_image(photo_check.small(c["image"])), chosen))
    looked = [(c, p) for c, p in zip(chosen, photos) if p]
    if not looked:
        return False
    blocks = photo_check.content(title, description, lot_photos, looked, _image_mime)
    found = photo_check.read(
        _call_with_retry(lambda: photo_check.ask(client, blocks)), [c for c, _ in looked])
    db.refresh(e)
    # Re-priced while the model was looking: this answer is about other comps.
    if found is None or e.comps != comps:
        return False
    e.photo_check, e.photo_check_note = found["check"], found["note"]
    e.photo_labels = found["labels"]
    db.commit()
    return True


def _progress(db: Session, e: models.Enrichment, text: str | None) -> None:
    """Publish a live stage update — the UI polls and shows this next to the
    spinner, so the user sees exactly what the worker is doing right now."""
    e.progress = text
    db.commit()


# --- Same title, one pricing (services/twins.py) ----------------------------

# What an identical listing inherits: the identification and the value.
# Bid guidance (max bid, ROI, profit) is recomputed per lot - bids differ.
_TWIN_FIELDS = ("enriched_title", "verdict", "confidence", "ai_source", "notes",
                "identity_note", "fraud_note", "auth_required")
_TWIN_PRICE_FIELDS = ("est_resale", "price_low", "price_high", "comp_count", "comps", "comp_query",
                      "gold_check", "gold_check_note",
                      "photo_check", "photo_check_note", "photo_labels")
_TWIN_SUFFIX_RE = re.compile(r"\s*·\s*same title as lot .*$")


def _priced_twin(db: Session, lot: models.Lot):
    """(lot, enrichment) of the most recently priced lot with this lot's
    title, or None - including when the title is too generic to group."""
    key = twins.title_key(lot.title)
    if key is None:
        return None
    return (db.query(models.Lot, models.Enrichment)
              .join(models.Enrichment, models.Enrichment.lot_id == models.Lot.id)
              .filter(twins.key_sql() == key, models.Lot.id != lot.id,
                      models.Enrichment.status == "success",
                      models.Enrichment.est_resale.isnot(None))
              .order_by(models.Enrichment.last_attempted_at.desc().nullslast(),
                        models.Lot.id)
              .first())


def _copy_from_twin(lot: models.Lot, e: models.Enrichment,
                    src_lot: models.Lot, src_e: models.Enrichment) -> None:
    """Price `lot` exactly as its same-title twin is priced. Anything the
    user set by hand on this lot stays."""
    marks = set(e.user_overrides or [])
    for f in _TWIN_FIELDS:
        # Never blank out what this lot already knows: a comps-only twin
        # has no AI title to give.
        if f not in marks and getattr(src_e, f) is not None:
            setattr(e, f, getattr(src_e, f))
    if "est_resale" not in marks:
        for f in _TWIN_PRICE_FIELDS:
            setattr(e, f, getattr(src_e, f))
        base = _TWIN_SUFFIX_RE.sub("", src_e.price_source or "")
        e.price_source = f"{base} · same title as lot {src_lot.lot_number or src_lot.lot_id}"
    # A comps-only twin ('pending': priced, AI pass still owed) passes that
    # state on; a lot the AI has already seen stays 'success'.
    e.status = "success" if "success" in (src_e.status, e.status) else src_e.status
    e.error_message = None
    e.progress = None
    _apply_roi(lot, e)


def _share_with_twins(db: Session, lot: models.Lot, e: models.Enrichment) -> int:
    """Copy a freshly priced lot onto every other lot with its title, so
    none of them spends its own AI call or comp lookup. A twin the worker
    is holding right now is left alone - it copies this one when it runs.
    Returns how many were updated."""
    key = twins.title_key(lot.title)
    if key is None or e.est_resale is None:
        return 0
    q = (db.query(models.Lot, models.Enrichment)
           .join(models.Enrichment, models.Enrichment.lot_id == models.Lot.id)
           .filter(twins.key_sql() == key, models.Lot.id != lot.id))
    if e.status == "success":
        q = q.filter(or_(models.Enrichment.status != "queued",
                         models.Enrichment.claimed_at.is_(None),
                         models.Enrichment.claimed_at < jobs._stale_cutoff()))
    else:
        # A comps-only value goes only where nothing better is on its way:
        # a twin queued for its AI pass keeps its place in the queue.
        q = q.filter(models.Enrichment.status.in_(("pending", "failed")))
    rows = q.all()
    for sib_lot, sib_e in rows:
        _copy_from_twin(sib_lot, sib_e, lot, e)
    if rows:
        db.commit()
    return len(rows)


def match_twins(db: Session, dry_run: bool = False,
                auction_ids: list[int] | None = None) -> dict:
    """One-off catch-up for lots priced before twins shared: in every group
    of same-title lots, make every lot match the most recently priced one
    (an AI-priced one over a comps-only one). Spends nothing - it copies.
    dry_run only counts what would change; auction_ids limits it to those
    auctions' lots."""
    from collections import defaultdict
    groups = defaultdict(list)
    q = (db.query(models.Lot, models.Enrichment)
           .join(models.Enrichment, models.Enrichment.lot_id == models.Lot.id))
    if auction_ids:
        q = q.filter(models.Lot.auction_id.in_(auction_ids))
    for lot, e in q.all():
        key = twins.title_key(lot.title)
        if key is not None:
            groups[key].append((lot, e))
    out = {"groups": 0, "lots_changed": 0, "lots_newly_priced": 0, "dry_run": dry_run}
    for members in groups.values():
        priced = [m for m in members if m[1].est_resale is not None
                  and m[1].status in ("success", "pending")]
        if len(members) < 2 or not priced:
            continue
        leader = max(priced, key=lambda m: (m[1].status == "success",
                                            m[1].last_attempted_at is not None,
                                            m[1].last_attempted_at, m[0].id))
        target = leader[1].est_resale
        changing = [m for m in members if m is not leader
                    and "est_resale" not in (m[1].user_overrides or [])
                    and (m[1].est_resale is None or str(m[1].est_resale) != str(target))
                    # a comps-only leader only fills in lots nothing better is coming to
                    and (leader[1].status == "success"
                         or m[1].status in ("pending", "failed"))]
        if not changing:
            continue
        out["groups"] += 1
        out["lots_changed"] += len(changing)
        out["lots_newly_priced"] += sum(1 for m in changing if m[1].est_resale is None)
        if not dry_run:
            if auction_ids:
                for lot, e in changing:
                    _copy_from_twin(lot, e, *leader)
                db.commit()
            else:
                _share_with_twins(db, *leader)
    return out


def ai_done(e: models.Enrichment | None) -> bool:
    """AI has already priced this lot. It is then locked: no button and no
    bulk path runs AI or a comp lookup on it again. A 'success' the AI never
    actually saw (ai_source missing or 'none' - it was unreachable) is not
    AI-priced and stays open to a retry."""
    return (e is not None and e.status == "success"
            and e.ai_source not in (None, "none"))


def ai_done_sql():
    """ai_done() as a SQL condition, for the bulk paths to exclude."""
    return and_(models.Enrichment.status == "success",
                models.Enrichment.ai_source.isnot(None),
                models.Enrichment.ai_source != "none")


def run_comps(lot_db_id: int) -> None:
    """One lot, sold comps only, from its row's "Price with comps" button.
    The same plan / lookup / apply as a bulk re-price, without the job - so
    it works while a bulk re-price is running. No AI; the lot comes back
    'pending', still owed an AI look if it turns out worth one."""
    db: Session = SessionLocal()
    try:
        lot = db.query(models.Lot).filter(models.Lot.id == lot_db_id).first()
        e = lot.enrichment if lot else None
        if e is None or e.status != "queued":
            return
        try:
            plan = _plan_reprice_lot(db, lot_db_id)
            db.commit()
            comps = None
            if plan["kind"] == "title":
                comps = plan.get("comps")
            elif plan["kind"] == "network":
                comps = _fetch_reprice_comps(plan)
            if plan["kind"] in ("title", "network"):
                _apply_reprice(db, plan, comps)
        except Exception as exc:  # noqa: BLE001 - the lot goes back to waiting, not failed
            logger.warning("Comps for lot %s failed: %s", lot_db_id, exc)
            db.rollback()
        db.expire_all()
        e = db.query(models.Enrichment).filter(models.Enrichment.lot_id == lot_db_id).first()
        if e is not None and e.status == "queued":
            e.status = "pending"
            e.claimed_at = None
            e.progress = None
            db.commit()
    finally:
        db.close()


def _check_photos_quietly(db: Session, lot: models.Lot, e: models.Enrichment) -> None:
    try:
        _check_photos(db, lot, e)
    except Exception as exc:  # noqa: BLE001 - a missing photo check must not fail the lot
        db.rollback()
        logger.warning("Photo check failed for lot %s: %s", lot.id, exc)


def _share_quietly(db: Session, lot: models.Lot, e: models.Enrichment) -> None:
    try:
        _share_with_twins(db, lot, e)
    except Exception as exc:  # noqa: BLE001 - sharing is a saving, never a failure
        logger.warning("Sharing lot %s with same-title lots failed: %s", lot.id, exc)
        db.rollback()


def run_enrichment(lot_db_id: int) -> None:
    """Entry point called from the background task. Opens its own DB session
    since it runs outside the request/response cycle's session lifetime."""
    db: Session = SessionLocal()
    try:
        lot = db.query(models.Lot).filter(models.Lot.id == lot_db_id).first()
        if not lot:
            logger.warning("Lot %s vanished before enrichment ran", lot_db_id)
            return

        e = lot.enrichment
        # Cancelling a batch flips queued lots back to 'pending'; anything
        # not still queued was cancelled before its turn came up.
        if e.status != "queued":
            return
        # Same title as a lot already priced: it is the same item. Copy, and
        # spend nothing. Only on a lot's first pricing - re-running one that
        # already has a value is a request for a fresh look, which then
        # flows to its twins below.
        twin = _priced_twin(db, lot) if e.est_resale is None else None
        if twin:
            e.last_attempted_at = datetime.now(timezone.utc)
            _copy_from_twin(lot, e, *twin)
            db.commit()
            return

        # Multi-item lots go to the itemized vision pass instead: pricing a
        # "Lot of Assorted Tools" as if it were one product is meaningless.
        # Needs a photo to inspect; without one, fall through to enrich.
        # A printed retail price covers the whole lot, so it makes the vision
        # pass an expense with nothing to buy.
        if (looks_multi_item(lot.title)
                and pricing.retail_from_title(lot.title) is None
                and (lot.fullsize_url or lot.hd_thumbnail_url
                     or lot.thumbnail_url)):
            e.queued_task = "inspect"
            db.commit()
            db.close()
            run_inspection(lot_db_id)
            return
        e.last_attempted_at = datetime.now(timezone.utc)

        try:
            with timed("enrich", "lot", auction_id=lot.auction_id,
                       label=(lot.title or "")[:60]) as ph:
                _enrich(lot, e, db, phase=ph)
                ph.add(1)
                ph.note(ai_source=e.ai_source, comps=e.comp_count,
                        price_source=(e.price_source or "")[:40])
            e.status = "success"
            e.error_message = None
        except Exception as exc:  # noqa: BLE001 — one lot failing must not kill a batch
            logger.warning("Enrichment failed for lot %s: %s", lot_db_id, exc)
            e.status = "failed"
            e.error_message = str(exc)
        e.progress = None
        db.commit()
        if e.status == "success":
            try:
                _verify_gold(db, lot, e)
            except Exception as exc:  # noqa: BLE001 — the audit must not fail the lot
                logger.warning("Gold check failed for lot %s: %s", lot_db_id, exc)
            try:
                _check_str(db, lot, e)
            except Exception as exc:  # noqa: BLE001 — nor the STR check
                logger.warning("STR check failed for lot %s: %s", lot_db_id, exc)
            _check_photos_quietly(db, lot, e)
            _share_quietly(db, lot, e)
    finally:
        db.close()




@contextmanager
def _step(phase, name: str):
    """Time an inner step, or do nothing when no phase is recording."""
    if phase is None:
        yield
        return
    with phase.sub(name):
        yield


def apply_bolo_match(e: models.Enrichment, title: str, description: str,
                     protected=frozenset()) -> bool:
    """Write the BOLO fields onto an enrichment row. True if a brand matched.

    Pulled out of _enrich so IMPORT can call it too. The match is regex over
    the title and description: free, deterministic, and it needs nothing the
    import has not already fetched. That is what makes a BOLO-filtered
    import possible at all — the decision can be made before a cent is spent
    on the AI pass.

    Idempotent, so enrichment re-running over an already-matched row just
    writes the same values back.
    """
    match = bolo_matcher.match(title or "", description or "")
    if "bolo_brand" in protected:
        return bool(match)
    if not match:
        # A tag from an older rule must not outlive it.
        if e.bolo_brand:
            e.bolo_brand = e.bolo_category = e.bolo_confidence = None
            e.matched_model = e.target_buy_price = e.ship_class = None
            if "bolo_tier" not in protected:
                e.bolo_tier = None
        return False
    e.bolo_brand = match["brand"]
    e.bolo_category = match["category"]
    if "bolo_tier" not in protected:
        e.bolo_tier = str(match["tier"]) if match["tier"] is not None else None
    e.bolo_confidence = match["confidence"]
    e.matched_model = match["matched_model"]
    e.target_buy_price = match["target_buy_high"]
    e.ship_class = match["ship_class"]
    # Broader than the BOLO file's own flag (tier-3 only): ANY luxury or
    # sneaker match needs authentication before its comps mean anything —
    # a $45 "Hublot" is a replica until proven otherwise.
    # A regrade passes auth_required as protected: an AI pass may have set it.
    if "auth_required" in protected:
        return True
    e.auth_required = bool(
        match.get("auth_required")
        or match.get("category") in {
            "luxury", "luxury_mid", "luxury_watch", "sneakers",
            "designer_eyewear", "premium_eyewear",
            # 14K/sterling values hinge on the metal being real —
            # the Watermark audit's top golds were unflagged jewelry.
            "precious_metals", "gold", "silver", "jewelry",
        }
    )
    return True


def _enrich(lot: models.Lot, e: models.Enrichment, db: Session,
            phase=None) -> None:
    title = lot.title or ""
    description = lot.description or ""
    # Fields the user hand-corrected are never overwritten by re-enrichment.
    protected = set(e.user_overrides or [])

    # --- 0. Boilerplate rows are not items ---
    # "More Lots Loading", "Pick Up Location" and kin get no AI call, no
    # comp lookup, and no number — every cent spent on one buys a confident
    # price for nothing. Marked success so bulk enrich never re-queues it.
    if pricing.is_placeholder_title(title):
        e.enriched_title = None
        e.verdict = None
        e.ai_source = "none"
        e.est_resale = None
        e.price_low = None
        e.price_high = None
        e.comp_count = 0
        _set_comps(e, None)
        e.price_source = "placeholder title — not an item, not priced"
        e.max_bid = None
        e.est_roi = None
        e.profit = None
        e.roi_status = None
        _progress(db, e, None)
        return

    # --- 1. BOLO match (free, deterministic) ---
    _progress(db, e, "matching against BOLO brand list…")
    with _step(phase, "bolo"):
        apply_bolo_match(e, title, description, protected)

    # --- 2. AI title + condition verdict ---
    # Unless the house already told us everything the model would: the retail
    # price is printed on the front of the title, and the condition grade
    # with it. Reading those costs nothing, so an entire Amazon overstock
    # catalogue enriches without a single model call.
    ai = None
    from_title = pricing.retail_from_title(title) is not None
    if from_title:
        _progress(db, e, "reading the price off the title…")
        if "enriched_title" not in protected:
            e.enriched_title = pricing.title_without_retail_prefix(title)[:80] or None
        if "verdict" not in protected:
            e.verdict = pricing.condition_from_title(title)
        e.confidence = "strong"
        e.ai_source = "title"
        if "notes" not in protected:
            e.notes = ("Retail price and condition read from the lot title — "
                       "no AI spend on this lot.")
    elif len(description.strip()) >= MIN_DESC_FOR_TEXT_PASS:
        _progress(db, e, "AI reading the description…")
        with _step(phase, "ai_text"):
            ai = _call_text(title, description)
        e.ai_source = "text"
    # The photo pass is the expensive one — never reach for it on a lot whose
    # price and condition were already free.
    if not from_title and (ai is None or not ai.get("confident")):
        # Comps have already put a number on this lot, so this is the
        # deliberate "look closer" the user paid for: read several photos.
        # A lot with no value yet is the cheap first pass - one photo.
        deep = e.est_resale is not None
        urls = lot_image_urls(lot, DEEP_IMAGE_MAX if deep else 1)
        _progress(db, e, f"AI examining {'the photos' if len(urls) > 1 else 'the photo'}…")
        with _step(phase, "image_download"):
            # Largest first. The vision pass was reading 120px thumbnails when
            # a full photo was on file: a Denon deck's model came back as
            # "DR-M11" - a guess from the layout - and priced against
            # three-head decks worth four times as much. The badge on the
            # full photo says DRM-555. The itemized pass always did this.
            image_bytes = _download_images(urls)
        if image_bytes:
            with _step(phase, "ai_vision"):
                vision = _call_vision(title, image_bytes, description)
            if vision is not None and (ai is None or vision.get("confident")):
                ai = vision
                e.ai_source = "vision"
    if ai:
        if "enriched_title" not in protected:
            e.enriched_title = (ai.get("enriched_title") or "")[:80] or None
        if "verdict" not in protected:
            e.verdict = ai.get("verdict")
        e.confidence = "strong" if ai.get("confident") else "weak"
        if "notes" not in protected:
            e.notes = ai.get("notes")
        # The AI saw the actual item, so its ship-tier judgment beats the
        # title-regex guess from import (which can't tell a table from a
        # table lamp). Runs before ROI so the logistics penalty uses it.
        ship = (ai.get("ship") or "").upper()
        if ship in ("EASY", "NEUTRAL", "HARD") and "logistics_ease" not in protected:
            lot.logistics_ease = ship
            _mark_ai_ship(e)
        _take_ai_weight(e, ai.get("weight_lb"))
    elif e.ai_source is None:
        e.ai_source = "none"

    # --- 3. Comps (skipped entirely when the user hand-set the resale) ---
    if "est_resale" not in protected:
        # Liquidation catalogues (Amazon returns/overstock) print the retail
        # price at the front of the title. That beats a comp search on this
        # kind of stock — the goods are new and generic, so keyword comps
        # come back full of unrelated listings — and it costs nothing.
        # Expensive claims get cross-checked though: printed MSRPs run
        # stale or inflated, and verified_title_price takes the lower of
        # claim and market when real money is at stake.
        _progress(db, e, "pricing from the title (checking big claims)…")
        # Set before the branch: the retail-title path never assigns it, and
        # the price log wants to know what was searched either way.
        search_title = e.enriched_title or title
        # The AI's title is only a better search than the listing's when it
        # is TRUE. Three lots were mispriced by an order of magnitude on an
        # identifier the vision pass asserted that the listing never had - a
        # model number, a card number, a quantity - each with full
        # confidence, and the comp filters cannot object to a claim the
        # query itself makes. So: any identifier in the AI title that the
        # listing text (title + description) does not contain means the
        # search uses the listing's own title, the claim is recorded on the
        # row, and the lot cannot be a gold mine until a human settles it.
        # A title the user set by hand is authoritative - "Denon DRM-555"
        # typed from the badge in the photo is exactly the correction this
        # guard exists to prompt, not an invention to flag.
        claims = ([] if "enriched_title" in protected
                  else pricing.invented_identifiers(
                      f"{title} {description or ''}", e.enriched_title, bolo_matcher))
        if claims:
            search_title = title
            e.identity_note = ", ".join(claims)[:200]
        else:
            e.identity_note = None
        # Funko fraud guards: an unauthenticated signature is searched as
        # the plain pop, a loose one against loose pops. A hand-set title is
        # the user's call and is searched as typed.
        fk = funko.assess(f"{title} {description or ''}")
        if "enriched_title" not in protected:
            search_title = funko.search_query(search_title, fk)
        e.fraud_note = fk["note"] if fk else None
        if fk and fk["authenticator"]:
            e.auth_required = True
        titled = pricing.verified_title_price(title, e.enriched_title)
        if titled:
            comps = titled
        else:
            _progress(db, e, "searching eBay for comparable sales…")
            pricing.soldcomps_usage_reset()
            with _step(phase, "comps"):
                comps = _look_up(search_title, _made_of(lot, search_title))
            if phase is not None:
                # What the comps step spent on SoldComps itself: requests
                # sent, time on the wire, answers from cache. The rest of
                # the step is our own throttle queue and any eBay fallback.
                phase.note(soldcomps=pricing.soldcomps_usage())
        mult = CONDITION_MULTIPLIER.get(e.verdict, 1.0)
        prior_resale = e.est_resale
        if not comps["est_resale"] and e.est_resale is not None:
            # The lookup came back empty, and we already had a number.
            # Every failure path in lookup_comps - no key, breaker open,
            # quota wall, non-200 - returns exactly this shape, which is
            # indistinguishable from "nothing like this has ever sold".
            # Overwriting a working estimate on that basis is how one
            # re-price during an outage erased values: a DeWalt DCF825 went
            # from $19.49 to nothing in a single click. Keep what we had,
            # and leave a trace so the trail can finally tell "no sold
            # history" apart from "the API returned nothing".
            price_log.record(
                lot.id, None, method="empty", chosen=False,
                note=(f"lookup returned nothing; kept "
                      f"${float(e.est_resale):.2f} "
                      f"({e.price_source or 'unknown source'})"),
                query=search_title)
        else:
            e.est_resale = (round(float(comps["est_resale"]) * mult, 2)
                            if comps["est_resale"] else None)
            e.price_low = (round(float(comps["price_low"]) * mult, 2)
                           if comps["price_low"] else None)
            e.price_high = (round(float(comps["price_high"]) * mult, 2)
                            if comps["price_high"] else None)
            e.comp_count = comps["comp_count"]
            e.price_source = comps["price_source"]
            if e.est_resale is not None:
                price_log.record(lot.id, float(e.est_resale), method="comps",
                                 price_source=e.price_source,
                                 comp_count=e.comp_count, query=search_title)
            # .get: the retail-in-title path predates the comps key on some
            # builders — missing simply means no evidence rows to show.
            _set_comps(e, comps.get("comps") or None)
            e.comp_query = comps.get("comp_query")
            if mult != 1.0 and comps["price_source"]:
                e.price_source += f" ×{mult:g} condition"
            _apply_estimate_cap(lot, e)
        # A changed value voids its old audit - the check certified a number
        # that no longer exists. The bulk path has always done this; this
        # path did not, so a lot re-identified from a $771 Topps rookie to a
        # $53 Upper Deck card kept the demotion and the note about the $771
        # comp, and could never be audited again. The kept-value path above
        # leaves the audit standing on purpose: the number it certified is
        # still the number on display.
        if str(prior_resale) != str(e.est_resale):
            e.gold_check = None
            e.gold_check_note = None

    # --- 4. ROI ---
    _progress(db, e, "computing max bid and ROI…")
    _apply_roi(lot, e)


def _made_of(lot: models.Lot, search_title: str | None = None) -> dict | None:
    """What a jewelry lot is made of, from everything the listing says plus
    a karat mark the AI read off the photo. None when it isn't jewelry."""
    title = lot.title or ""
    made_of = jewelry.assess(title, lot.description, lot.category)
    if search_title and search_title != title and (not made_of or made_of["metal"] == "unstated"):
        # The photo can settle what the listing left out, not overrule it.
        made_of = jewelry.assess(search_title, lot.description, lot.category)
    if made_of:
        weighed = metal.assess(title, lot.description)
        made_of["grams"] = weighed["grams"] if weighed else None
        # No stone anywhere in the listing or in what the AI saw.
        made_of["plain"] = not pricing._stones(
            f"{title} {search_title or ''} {lot.description or ''}")
    return made_of


def _look_up(search_title: str, made_of: dict | None) -> dict:
    return (pricing.lookup_comps(search_title, made_of) if made_of
            else pricing.lookup_comps(search_title))


def _apply_roi(lot: models.Lot, e: models.Enrichment) -> None:
    """ROI verdict from whatever est_resale is currently on the enrichment.
    Always compute the ceiling when we have a resale estimate — even on
    red-flagged lots, knowing max_bid is useful context. Red flags and
    unreachable pickups just can't be GOLD MINEs."""
    # Matched on the words, not the exact phrase: the AI also writes
    # "damaged, or for parts", which slipped past as a GOLD MINE.
    red_flag = bool(e.verdict and _RED_FLAG_RE.search(e.verdict))
    # The gold or silver in it, at today's spot price. Melt is a floor under
    # the resale: a piece can always be sold for its metal, whatever the
    # comps said (the AI audit once valued a 5.08g 14K bracelet at $45).
    # Shipping weight: the AI's when it has looked, else the item-type guess,
    # refreshed every grade so a ship-tier change reaches it.
    if getattr(e, "weight_source", None) != "ai":
        e.weight_lb = weight.estimate(
            lot.title, lot.logistics_ease, metal.small_piece_grams(lot.title, lot.description))
        e.weight_source = "est" if e.weight_lb is not None else None
    mi = metal.assess(lot.title, lot.description)
    made_of = _made_of(lot, None if e.identity_note else e.enriched_title)
    if made_of and made_of["metal"] == "base":
        mi = None                       # "925 silver and brass alloy" has no melt
    e.metal_label = (mi["label"] if mi
                     else jewelry.LABELS.get(made_of["metal"]) if made_of else None)
    e.metal_grams = mi["grams"] if mi else None
    melt = metal.melt_value(mi)
    # The AI confirmed the price on the strength of metal that isn't there
    # (a ring size read as grams): its word goes with it, and it looks again.
    if (getattr(e, "gold_check", None) == "confirmed" and getattr(e, "melt_value", None)
            and (melt or 0) < 0.6 * float(e.melt_value)):
        e.gold_check = e.gold_check_note = None
    e.melt_value = melt
    floor = round(melt * MELT_FLOOR_SHARE, 2) if melt else 0.0
    comps_value = float(e.est_resale) if e.est_resale else 0.0
    # The low end of the house's printed retail estimate caps the comps: a
    # generic title comps against the name-brand item (#660: cheap shelving
    # at $40 against the house's own $15-25), and "$20-40" means count on
    # $20. Your own edit to the value stands, and so do comps that name the
    # lot's own model - those are the item, not a lookalike.
    house_retail = pricing.retail_from_description(lot.description)
    src, _, prior = (e.price_source or "").partition(" · capped at house retail")
    # Recapped (the rule moved): keep what the comps said the first time.
    m = re.search(r"comps said \$([\d.]+)", prior)
    said = float(m.group(1)) if m else None
    model_comps = pricing.comps_name_the_model(lot.title, e.comps)
    if "est_resale" in set(e.user_overrides or []):
        pass
    elif said is not None and model_comps:
        # Capped under an earlier rule, but its comps name its model: the
        # comps' own figure comes back.
        e.price_source = src
        e.est_resale = comps_value = said
    elif house_retail and (said or comps_value) > house_retail and not model_comps:
        said = said if said is not None else comps_value
        e.price_source = f"{src} · capped at house retail ${house_retail:.0f} (comps said ${said:.2f})"
        e.est_resale = comps_value = house_retail
    value = max(comps_value, floor)
    melt_backed = floor > comps_value
    if value:
        # Everything logistics costs on this lot: freight in from the
        # auction house, plus packing and fee drag on the way back out.
        penalty = (LOGISTICS_COST.get(lot.logistics_ease or "NEUTRAL", 6.50)
                   + _inbound_shipping(lot))
        effective_bid = float(max(lot.current_bid or 0, lot.next_bid or 0,
                                  MIN_ASSUMED_BID))
        # Use the auction house's real premium when we know it (18% houses
        # were being graded at the 15% default).
        mult = getattr(lot.auction, "buyer_premium_mult", None) if lot.auction else None
        premium = (float(mult) - 1) if mult else financials.BUYERS_PREMIUM
        lead = financials.evaluate_lead(
            resale_value=value,
            current_bid=effective_bid,
            logistics_penalty=penalty,
            dts=0.0,  # no sell-through data yet — don't fail lots on it
            buyers_premium=premium,
        )
        e.max_bid = lead.max_bid
        e.est_roi = lead.roi
        # The all-in number the ROI is actually computed against: hammer +
        # premium + tax + freight in, packing and fee drag. Stored so the UI can
        # show WHY a $15 "est cost" item returns 12% and not 300%.
        e.all_in_cost = lead.total_cost
        # One listing's asking price isn't evidence — every wrong gold mine
        # in the Watermark audit ($2 bills "worth" $260, a $487 pearl ring)
        # traced to a single generic active comp. The numbers stay for
        # context; the GOLD MINE badge requires at least 2 agreeing comps.
        # A retail price printed in the lot title is the exception: it's one
        # data point but an authoritative one, not a hopeful asking price.
        # A titled vehicle can price out "profitably" ($5,679 max on a
        # $12,500 school bus, math intact) and still be no part of this
        # business — DMV paperwork, not a parcel. Gate, don't delete: the
        # numbers stay visible, the badge never mints, the audit never
        # spends on it.
        titled_vehicle = (settings_store.flag(
                              "exclude_titled_vehicles",
                              settings_store.EXCLUDE_VEHICLES_DEFAULT)
                          and pricing.is_titled_vehicle(lot.title or "",
                                                        lot.category))
        from_title = (e.price_source or "").startswith("retail $")
        # An audit-corrected value is the auditor's own appraisal — a
        # deliberate second opinion outranks the comp count that priced the
        # number it replaced. A CONFIRMED value has the same standing: the
        # auditor is the second agreeing source the thin gate demands, and
        # any value change clears gold_check, so the exemption can't
        # outlive the number it vouched for.
        audit_backed = ((e.price_source or "").startswith("audit-corrected")
                        or e.gold_check in ("confirmed", "corrected"))
        # The user's switches for what makes a gold mine (services/gold_rules).
        rules = gold_rules.current()
        min_profit = rules["min_profit_usd"]
        max_lb = rules["max_weight_lb"]
        thin_evidence = (rules["two_comps"] and (e.comp_count or 0) < 2
                         and not (from_title or audit_backed or melt_backed))
        # Priced from pieces made of something better: a brass ring by six
        # 14K diamond ones. Your own value and the metal's worth don't rest
        # on those comps, so they stand. An auditor's correction doesn't:
        # with no comp of the right kind it is one guess replacing another.
        wrong = (None if (from_title or melt_backed
                          or "est_resale" in set(e.user_overrides or []))
                 else jewelry.wrong_comps(made_of, e.comps, lot.title, e.comp_count,
                                          float(e.est_resale) if e.est_resale else None)
                 or (pricing.wrong_stones(lot.title, e.comps, e.comp_count)
                     if made_of else None)
                 # The auditor saw the weight and the photos, and moved the
                 # value off these comps for being the wrong size.
                 or (None if (e.price_source or "").startswith("audit-corrected")
                     else jewelry.wrong_pieces(made_of, lot.title, e.comps, e.comp_count)))
        e.profit = lead.profit
        # An audit demotion stands until the VALUE changes (which clears
        # gold_check) — recomputing ROI on a new bid or a reprice must not
        # resurrect the badge. Without this, every hourly bid refresh
        # re-minted golds the audit had already rejected.
        demoted = getattr(e, "gold_check", None) == "demoted"
        # The AI title asserted an identifier the listing never had, so the
        # value came from the listing's own title and nobody has confirmed
        # what the item is. A gold badge is a claim about identity as much
        # as price; it waits for a human (correcting the title lifts this).
        identity_uncertain = bool(getattr(e, "identity_note", None))
        # A listing that calls its Funko custom, bootleg or fan-made is not
        # the item the comps describe, whatever they say it's worth.
        fk = funko.assess(f"{lot.title or ''} {lot.description or ''}")
        not_genuine = bool(fk and fk["block"])
        # A gold mine has to be worth the trip: the max bid is the most you
        # can pay and still hit the target ROI AND clear the minimum profit.
        # The Rare Estate audit had 43 of 58 gold mines under $10 each at
        # max - costume pieces resold for $18-22. Rejecting every lot whose
        # ROI ceiling cleared under $10 then failed a $40 lantern sitting at
        # a $2 bid (#660): the cure is a lower ceiling, not no ceiling.
        acq = financials.acquisition_multiplier(premium)
        min_profit_ceiling = max(0.0, round(
            (value * (1 - financials.PLATFORM_FEE) - penalty
             - financials.BUFFER - min_profit) / acq, 2))
        small_win = False
        if rules["min_profit"] and min_profit_ceiling < float(lead.max_bid):
            e.max_bid = min_profit_ceiling
            small_win = (lead.status == "GOLD MINE"
                         and effective_bid > min_profit_ceiling)
        too_heavy = (rules["weight"] and e.weight_lb is not None
                     and float(e.weight_lb) > max_lb)
        # Everything you sell goes out in one poly mailer (the user's call,
        # 2026-10-28); a lot that won't fit it is not worth buying.
        mailer_size = mailer.current_size()
        too_big = rules["mailer"] and not mailer.fits(
            lot.title, lot.description, lot.logistics_ease, e.weight_lb, mailer_size)
        # Its low bid is only early: see services/luxury.
        luxury_watch = (rules["no_luxury_watches"]
                        and luxury.is_luxury_watch(lot.title, lot.category))
        e.roi_status = ("PASS" if (red_flag or lot.unreachable_pickup or luxury_watch
                                   or too_big or too_heavy
                                   or titled_vehicle or not_genuine
                                   or identity_uncertain or wrong
                                   or thin_evidence or demoted or small_win)
                        else lead.status)
        if demoted or wrong or luxury_watch:
            # The auditor rejected this number and offered no replacement.
            # A ceiling, a profit and an ROI computed from it are guidance
            # derived from a rejected number - a LeBron rookie showed a
            # struck-through $771 beside a $326 max bid that only made
            # sense if the $771 were true. The value stays for context
            # (the UI strikes it through); the advice goes.
            e.max_bid = None
            e.est_roi = None
            e.profit = None
        # Name the gate, in gate order — the first one that blocked is the
        # one the user should read. NULL on a clean gold: nothing to explain.
        if red_flag:
            e.roi_reason = f"condition red flag: {e.verdict}"
        elif lot.unreachable_pickup:
            e.roi_reason = "pickup-only and outside your radius"
        elif titled_vehicle:
            e.roi_reason = "titled vehicle — excluded by your settings"
        elif luxury_watch:
            e.roi_reason = "luxury watch - kept out by your gold mine rules"
        elif too_big:
            e.roi_reason = f"won't fit your {mailer.size_label(mailer_size)} mailer"
        elif too_heavy:
            e.roi_reason = (f"{'about ' if e.weight_source != 'ai' else ''}"
                            f"{float(e.weight_lb):g} lb - over your {max_lb:g} lb limit")
        elif not_genuine:
            e.roi_reason = f"fraud check: listing says \"{fk['bootleg']}\" - not a genuine Funko"
        elif identity_uncertain:
            e.roi_reason = (f"identity uncertain: AI added {e.identity_note} - not in "
                            "the listing. Priced from the listing title; correct the "
                            "title to confirm what it is")
        elif wrong:
            e.roi_reason = wrong
        elif thin_evidence:
            n = e.comp_count or 0
            e.roi_reason = (f"only {n} comp{'s' if n != 1 else ''} — "
                            "the badge needs 2 agreeing")
        elif demoted:
            e.roi_reason = "audit demoted the value (see its note)"
        elif small_win and min_profit_ceiling <= 0:
            e.roi_reason = (f"under ${min_profit:.0f} profit at any bid - "
                            "the minimum for a gold mine")
        elif small_win:
            e.roi_reason = (f"bid ${effective_bid:.0f} already past "
                            f"${min_profit_ceiling:.0f}, the most you can pay and "
                            f"still clear ${min_profit:.0f}")
        elif e.roi_status == "PASS":
            # Quote the max the lot actually shows - after the $10-profit
            # cap - not the ROI-only ceiling under it: a Swarovski bell read
            # "past the $6 ceiling" beside a $0.40 max.
            shown_max = float(e.max_bid or 0)
            if lead.max_bid <= 0:
                e.roi_reason = "value too low to clear costs at any bid"
            elif shown_max <= 0 and rules["min_profit"]:
                e.roi_reason = (f"under ${min_profit:.0f} profit at any bid - "
                                "the minimum for a gold mine")
            else:
                e.roi_reason = (f"bid ${effective_bid:.0f} already past the "
                                f"${shown_max:.0f} ceiling")
        else:
            e.roi_reason = None
    else:
        # No usable price means no usable verdict. Leaving the previous run's
        # numbers in place is how a lot whose comps were just rejected stayed
        # the app's top "gold mine" at $3252 profit.
        e.max_bid = None
        e.profit = None
        e.est_roi = None
        e.roi_status = "PASS" if (red_flag or lot.unreachable_pickup) else None
        e.roi_reason = (f"condition red flag: {e.verdict}" if red_flag
                        else "pickup-only and outside your radius"
                        if lot.unreachable_pickup else "no resale value found")


GOLD_CHECK_PROMPT = """You are auditing a resale-auction buying decision. Be skeptical.

Lot title: {title}
Description: {description}
Identified as: {enriched_title}
Condition verdict: {verdict}
Claimed resale value: ${est_resale} — source: {price_source} ({comp_count} comps)
House estimate: {house_estimate}
Metal: {metal_note}
Current bid ${bid}; the app would bid up to ${max_bid}.

Is ${est_resale} a realistic eBay SOLD price for this EXACT item in this
condition{photo_note}? Frequent mistakes to catch: comps that matched a
different or premium product; costume jewelry priced as fine jewelry, or
plate priced as sterling; broken/for-parts items priced as working; one
item carrying a whole-pile total; hype or asking prices nowhere near what
actually sells.

Read the description before you answer. When it discloses something the
value ignores - missing parts, no power supply or key, untested, as-is,
damage - the realistic price is the one such a listing actually fetches,
which is usually far below the working-item comps.

Return ONLY valid JSON:
{{"plausible": true or false, "reason": string, "realistic_value": number}}
reason = one short sentence a reseller can act on.
realistic_value = YOUR estimate of what this exact item in this condition
actually sells for on eBay — a single number (the midpoint if you'd give a
range), 0 if it has no meaningful resale value. Required when plausible is
false: it replaces the claim you rejected."""


# A dollar figure in prose: "$80-150", "$80 - $150", "around $90".
_PROSE_VALUE_RE = re.compile(r"\$\s?(\d[\d,]*(?:\.\d{1,2})?)")


def _audit_says_higher(result: dict, claimed: float) -> bool:
    """True when the auditor's figure sits ABOVE the value it rejected -
    "implausible" meaning too low. Structured field first, then the prose,
    and a reason that names any figure below the claim is not an upward
    call: _audit_correction's below-the-claim rule owns that case."""
    if claimed <= 0:
        return False
    try:
        value = float(result.get("realistic_value"))
        if value > 0:
            return value > claimed
    except (TypeError, ValueError):
        pass
    figures = []
    for match in _PROSE_VALUE_RE.finditer(str(result.get("reason") or "")):
        try:
            figures.append(float(match.group(1).replace(",", "")))
        except ValueError:
            continue
    figures = [f for f in figures if f > 0 and abs(f - claimed) > 0.005]
    return bool(figures) and all(f > claimed for f in figures)


def _audit_correction(result: dict, claimed: float) -> float | None:
    """The auditor's own value, when usable: a positive number meaningfully
    below the claim it just rejected. Zero means 'no real value' (plain
    demotion says that better), and anything at or above the claim is
    incoherent with calling the claim implausible.

    Falls back to reading the number out of the reason text. The model
    regularly names a figure in prose and leaves realistic_value empty -
    a Swarovski member gift was rejected with "typically sell for $80-150"
    and still displayed the debunked $370, because the structured field
    was missing and the code would not guess. It does not have to guess:
    the number is right there in the sentence it just wrote.

    The first figure below the claim wins, which is deliberately the LOW
    end of a range. An auditor rejecting a value for being too high should
    not have its correction rounded up, and the reason usually restates the
    rejected figure too - excluded by the same below-the-claim rule.
    """
    try:
        value = float(result.get("realistic_value"))
    except (TypeError, ValueError):
        value = None
    if value is None:
        for match in _PROSE_VALUE_RE.finditer(str(result.get("reason") or "")):
            try:
                candidate = float(match.group(1).replace(",", ""))
            except ValueError:
                continue
            if 0 < candidate < claimed:
                value = candidate
                break
    if value is None or not 0 < value < claimed:
        return None
    return round(value, 2)


def _verify_gold(db: Session, lot: models.Lot, e: models.Enrichment, *,
                 candidate: bool = False) -> None:
    """Second-opinion audit on a fresh GOLD MINE — or, with candidate=True,
    on a thin-evidence lot the sweep wants a verdict on.

    Confirmed golds keep the badge (plus a ✓ in the UI), and a confirmed
    CANDIDATE is promoted to it: comp-less values come from the itemized
    vision pass summing what it reads in the photo, and the thin gate
    blocked every one of them no matter how good — 529 of 731 Vinted
    media piles, including an $8 lot the inspection priced at $225. The
    auditor is the second source of evidence the badge demands. An
    implausible value is REPLACED by the auditor's own estimate and the
    lot regraded on it — the audit note already said what the item really
    sells for, and discarding that left debunked numbers on display with
    no ROI signal. Only when the auditor offers no usable number does the
    lot fall to a plain demotion. Fail-open: if the call fails the lot
    stands unchanged, so the next sweep retries it. Hand-set prices are
    never second-guessed.

    Three halves so the bulk re-price can run the model call off-thread:
    _audit_plan reads the row, _audit_call talks to the network with no
    session in hand, _apply_audit writes the verdict. This is the three in
    order for the single-lot callers."""
    plan = _audit_plan(lot, e, candidate=candidate)
    if plan is None:
        return
    # House rule: never hold a transaction across the network.
    db.commit()
    result = _audit_call(plan)
    if result is None:
        return
    _apply_audit(db, lot, e, result, candidate=candidate)


def _audit_plan(lot: models.Lot, e: models.Enrichment, *,
                candidate: bool = False) -> dict | None:
    """The guards, and the prompt's inputs read off the row as plain values
    so the model call can run on another thread with no session. None when
    there is nothing to audit. est_resale rides along so a verdict that
    arrives after the value moved on can be recognised and dropped."""
    if not GOLD_CHECK or e.gold_check:
        return None
    if e.roi_status != "GOLD MINE" and not candidate:
        return None
    if "est_resale" in set(e.user_overrides or []):
        return None
    return {
        "lot_db_id": lot.id,
        "candidate": candidate,
        "est_resale": e.est_resale,
        "image_url": lot.fullsize_url or lot.hd_thumbnail_url or lot.thumbnail_url,
        "fields": dict(
            title=lot.title or "",
            description=(lot.description or "")[:800] or "(none)",
            enriched_title=e.enriched_title or "(none)",
            verdict=e.verdict or "(none)",
            est_resale=e.est_resale,
            price_source=e.price_source or "?",
            comp_count=e.comp_count or 0,
            house_estimate=(f"${float(lot.estimate_low):g}-${float(lot.estimate_high):g} "
                            f"(the auctioneer's own range — promotional, not market data)"
                            if getattr(lot, "estimate_low", None) else "(none given)"),
            # Without it the auditor worked from old prices - silver at $0.80
            # a gram, 2.47 g of 10K "worth $1.80" - and marked pieces down to
            # less than they melt for (2026-12-28).
            metal_note=(f"{float(e.metal_grams):g}g total, {e.metal_label}, metal worth about "
                        f"${float(e.melt_value):.0f} at TODAY'S spot price. Use this figure, not "
                        f"remembered metal prices. It cannot realistically sell for less."
                        if getattr(e, "melt_value", None) else "(no weight known)"),
            bid=lot.current_bid or 0,
            max_bid=e.max_bid or 0),
    }


def _audit_call(plan: dict) -> dict | None:
    """The network half: the photo, then the model's verdict. No session.
    None when the call failed or answered without a verdict (fail-open)."""
    image_bytes = _download_image(plan["image_url"])
    prompt = GOLD_CHECK_PROMPT.format(
        **plan["fields"], photo_note=", shown in the photo" if image_bytes else "")
    content = [{"type": "text", "text": prompt}]
    if image_bytes:
        content.insert(0, {"type": "image",
                           "source": {"type": "base64",
                                      "media_type": _image_mime(image_bytes),
                                      "data": base64.b64encode(image_bytes).decode()}})
    result = _call_with_retry(lambda: client.messages.create(
        model=MODEL, max_tokens=250,
        messages=[{"role": "user", "content": content}]).content[0].text)
    if result is None or not isinstance(result.get("plausible"), bool):
        return None
    return result


def _apply_audit(db: Session, lot: models.Lot, e: models.Enrichment, result: dict, *,
                 candidate: bool = False) -> None:
    """The write half of the audit: confirm, correct or demote, and commit."""
    reason = str(result.get("reason") or "")[:300]
    if result["plausible"]:
        e.gold_check = "confirmed"
        e.gold_check_note = reason or None
        # A confirmed candidate earns the badge: 'confirmed' now exempts
        # the thin gate in _apply_roi, so the promotion survives every
        # later regrade and bid refresh too.
        if candidate:
            _apply_roi(lot, e)
    else:
        e.gold_check_note = reason or "resale value judged implausible"
        search_title = e.enriched_title or lot.title
        if e.est_resale is not None:
            price_log.record(lot.id, float(e.est_resale), method="comps",
                             price_source=e.price_source,
                             comp_count=e.comp_count, chosen=False,
                             rejected=True, query=search_title,
                             note=f"audit rejected: {reason}"[:400])
        if _audit_says_higher(result, float(e.est_resale or 0)):
            # "Implausible" because it is too LOW. Every rejection used to
            # be read as too high, so an auditor saying a $1-bid LeBron
            # rookie at $56 "typically sells for $200-$400" demoted the lot
            # to PASS - the exact opposite of its point. The number on
            # display is one the auditor agrees is at least right, so it
            # stands as a floor: confirm it, keep the badge. Not raised to
            # the auditor's figure - one opinion pushing a value UP is the
            # risk the whole audit exists to catch in the other direction.
            e.gold_check = "confirmed"
            if candidate:
                _apply_roi(lot, e)
            db.commit()
            return
        corrected = _audit_correction(result, float(e.est_resale))
        if corrected is not None:
            e.gold_check = "corrected"
            # Both numbers are worth keeping: the gap between what the
            # comps claimed and what the auditor believed is the measure
            # of how far the comp search drifted.
            price_log.record(lot.id, float(e.est_resale), method="comps",
                             price_source=e.price_source,
                             comp_count=e.comp_count, chosen=False,
                             rejected=True, query=search_title,
                             note=f"audit: {reason}"[:400])
            price_log.record(lot.id, corrected, method="audit",
                             price_source="audit-corrected",
                             note=reason or None)
            e.price_source = (f"audit-corrected "
                              f"(comps said ${float(e.est_resale):g})")
            e.est_resale = corrected
            # Regrade on the corrected number: 'corrected' passes the
            # demotion gate, and the guard above means no second audit —
            # this value IS the audit's.
            _apply_roi(lot, e)
        else:
            e.gold_check = "demoted"
            # Regrade NOW, not on the next bid refresh: _apply_roi is where
            # a demoted lot loses its bid guidance, and ROI already ran
            # before this audit - so without this the lot kept showing a
            # max bid computed from the number just rejected.
            _apply_roi(lot, e)
    db.commit()


INSPECT_PROMPT = """These are photos of ONE multi-item auction lot titled: {title}

The listing description (may be empty):
{description}

Weigh the words and the photo by what each can actually show:
- WHAT IT IS: the photo leads. Descriptions are often generic or boilerplate.
  Take model numbers, sizes, counts and brands from the words when they give them.
- WHAT CONDITION IT IS IN: the words lead. "No hard drive", "no power cord",
  "missing parts", "untested", "as-is", "for parts", "cracked", "no key",
  "sold as found" are disclosures about things a photo CANNOT show - an absent
  internal part, a motor nobody plugged in. A tidy photo never overrides them.
  Grade the lot by the worst thing the words or the photos disclose, and say in
  notes which one it came from.


Identify each INDIVIDUALLY SELLABLE item you can actually read or recognize in
the photos - the SAME item seen in two photos is ONE item, never two — CD/DVD/book spines, game boxes, branded products, etc. For each,
give an eBay-searchable title (under 60 chars) AND your estimate of what that
item actually SELLS for secondhand in visible condition — a realistic eBay
sold price, not an asking price and not retail. Title items the way buyers
SEARCH: lead with the brand/franchise collectors type ("Ty Beanie Baby Peanut
Elephant Light Blue", not "vintage elephant plush"). For apparel/shoes, ALWAYS
carry the audience and size when shown (kids/youth/toddler/boys/girls/men's/
women's, size) — a kids item priced against adult listings is a wrong price.
For collectibles with famous rare variants (Beanie Babies, coins, cards):
price the EXACT variant you can see — color and tag generation matter — and
assume the COMMON variant unless the rare one's features are clearly
confirmed. Mass-produced 90s collectibles (Beanie Babies, Precious Moments,
Boyds) really sell for $5-25 each despite the legends; a light blue Peanut
is a $10 elephant, only the royal blue one is the famous one.
Skip anything you can't specifically identify — never guess or pad the list.
If the photo shows ONE cohesive product (a single bracelet, one appliance,
one doll), return it as exactly ONE item — never split its components
(charms on a bracelet, pieces of a chess set, keys on a keyboard) into
separate entries.
Max 12 items.

Return ONLY valid JSON:
{{"items": [{{"title": string, "est_value": number or null}}], "summary": string, "ship": string, "weight_lb": number}}
est_value = realistic secondhand SOLD price in USD; null only if you genuinely can't estimate.
summary = one sentence on what the lot contains overall.
ship = how hard the WHOLE lot is to ship, exactly one of "EASY" (fits a padded mailer or small box) | "NEUTRAL" (normal parcel or two) | "HARD" (furniture, appliance, oversized/freight)
weight_lb = your best estimate of the WHOLE lot's shipping weight in pounds, as a number
"""

MAX_INSPECT_ITEMS = 12

# The smallest item worth listing on its own. Summing every item in a mixed
# lot flatters it badly: thirty things at $12 totals $360, but that is thirty
# photographs, thirty listings and thirty parcels for $12 apiece. Nobody
# works that lot, so it should not outrank a single $300 item.
MIN_ITEM_VALUE = float(os.environ.get("MIN_ITEM_VALUE", "20"))

# What everything under that threshold is worth together — sold as one
# bundle, which is how filler actually moves, rather than individually or
# not at all. 0 disables the credit entirely.
FILLER_REALIZATION = float(os.environ.get("FILLER_REALIZATION", "0.2"))

# How far below MIN_ITEM_VALUE the vision pass must put an item before its
# comp lookup is skipped entirely. 1.5 means "confidently filler": a $20
# floor skips lookups only for items guessed under $30, so anything near
# the line still gets real market data.
FILLER_SKIP_MARGIN = float(os.environ.get("FILLER_SKIP_MARGIN", "1.5"))


def run_inspection(lot_db_id: int) -> None:
    """Itemized vision pass for mixed lots ("Lot of 10 CDs"): read the photo,
    identify each sellable item, price them individually, and total it up.
    Called from POST /lots/{id}/inspect as a background task."""
    db: Session = SessionLocal()
    try:
        lot = db.query(models.Lot).filter(models.Lot.id == lot_db_id).first()
        if not lot:
            return
        e = lot.enrichment
        # Same contract as run_enrichment: cancelling flips queued lots back
        # to 'pending', so anything no longer queued was cancelled before its
        # turn came up (this matters for resumed orphans, which can wait a
        # while — the live path runs within seconds of being queued).
        if e.status != "queued":
            return
        e.last_attempted_at = datetime.now(timezone.utc)
        twin = _priced_twin(db, lot) if e.est_resale is None else None
        if twin:
            _copy_from_twin(lot, e, *twin)
            db.commit()
            return
        try:
            _inspect(lot, e, db)
            e.status = "success"
            e.error_message = None
        except Exception as exc:  # noqa: BLE001
            logger.warning("Inspection failed for lot %s: %s", lot_db_id, exc)
            e.status = "failed"
            e.error_message = str(exc)
        e.progress = None
        db.commit()
        if e.status == "success":
            try:
                _verify_gold(db, lot, e)
            except Exception as exc:  # noqa: BLE001 — the audit must not fail the lot
                logger.warning("Gold check failed for lot %s: %s", lot_db_id, exc)
            try:
                _check_str(db, lot, e)
            except Exception as exc:  # noqa: BLE001 — nor the STR check
                logger.warning("STR check failed for lot %s: %s", lot_db_id, exc)
            _check_photos_quietly(db, lot, e)
            _share_quietly(db, lot, e)
    finally:
        db.close()


def _inspect(lot: models.Lot, e: models.Enrichment, db: Session) -> None:
    # Full-size image beats the thumbnails for reading spines/labels, and
    # once comps have priced the lot this is the deliberate look: read the
    # other photos too, since half a box is often only shown in photo three.
    deep = e.est_resale is not None
    urls = lot_image_urls(lot, DEEP_IMAGE_MAX if deep else 1)
    _progress(db, e, "downloading the full-size photos…")
    image_bytes = _download_images(urls)
    if not image_bytes:
        raise RuntimeError("no image available for inspection")

    _progress(db, e, "AI identifying each item in the photo…")
    result = _vision_json(
        INSPECT_PROMPT.format(
            title=lot.title or "",
            description=(lot.description or "")[:1500] or "(none)")
        + _photo_note(len(image_bytes)),
        image_bytes, max_tokens=800)
    if result is None:
        raise RuntimeError("vision call failed")

    items = (result.get("items") or [])[:MAX_INSPECT_ITEMS]
    lines = []
    keepers: list[float] = []   # items worth listing on their own
    filler_total = 0.0          # everything under MIN_ITEM_VALUE, bundled
    filler_max = 0.0
    priced = 0           # comp-priced KEEPERS — what the lot's value rests on
    ai_priced = 0
    filler = 0
    skipped_lookups = 0
    for i, item in enumerate(items, 1):
        item_title = (item.get("title") or "").strip()
        if not item_title:
            continue
        _progress(db, e, f"pricing item {i}/{len(items)}: {item_title[:40]}…")
        # Skip the comp lookup when the vision pass has already said this is
        # filler. Anything under MIN_ITEM_VALUE gets swept into one bundled
        # figure regardless, so comps bought here are paid for and thrown
        # away - and a box lot can hold twelve of them, each walking up to
        # four query variants.
        #
        # The guess has to be confidently low to skip: the threshold is
        # MIN_ITEM_VALUE with headroom, so an item the model puts near the
        # line still gets real comps. AI estimates skew optimistic, so a
        # low guess is the safe direction to trust.
        guess = _sane_estimate(item.get("est_value"))
        # "Even allowing generous headroom on an optimistic guess, this is
        # still filler." Comparing the raw guess to the floor would skip an
        # item the model puts at $25 - which could comp at $40 and deserve
        # its own listing. Discount it the way the no-comps path would,
        # then give it the margin, and only skip what clears neither.
        skip_ceiling = (guess * AI_ESTIMATE_REALIZATION * FILLER_SKIP_MARGIN
                        if guess is not None else None)
        if skip_ceiling is not None and skip_ceiling < MIN_ITEM_VALUE:
            value = round(guess * AI_ESTIMATE_REALIZATION, 2)
            filler_total += value
            filler_max = max(filler_max, value)
            filler += 1
            skipped_lookups += 1
            lines.append(f"{item_title} → ${value} (below the listing floor, "
                         f"not comped) · filler")
            continue
        comps = pricing.lookup_comps(item_title)
        if comps["est_resale"]:
            # Real market data always wins over the model's guess.
            value, tag = float(comps["est_resale"]), f"{comps['comp_count']} comps"
            from_comps = True
        else:
            # No comps — fall back to the AI's own sold-price estimate from
            # the same vision call, discounted because model guesses skew
            # optimistic.
            ai_val = (_sane_estimate(item.get("est_value"))
                      if AI_ESTIMATE_REALIZATION > 0 else None)
            if ai_val is None:
                lines.append(f"{item_title} → no comps")
                continue
            value = round(ai_val * AI_ESTIMATE_REALIZATION, 2)
            tag = "AI estimate, no comps"
            from_comps = False
        if value < MIN_ITEM_VALUE:
            # Filler. Counted as part of one bundled sale, not as its own
            # listing — otherwise a crate of $12 oddments outranks a real item.
            filler_total += value
            filler_max = max(filler_max, value)
            filler += 1
            lines.append(f"{item_title} → ${value} ({tag}) · filler")
            continue
        keepers.append(value)
        if from_comps:
            priced += 1
        else:
            ai_priced += 1
        lines.append(f"{item_title} → ${value} ({tag})")

    # A single cohesive product the model split anyway (7 charms of one
    # bracelet, $295 "total" for a $60 bracelet) must not be summed: the
    # biggest component's value stands in for the whole item. Multi-item
    # titles keep the sum, but keepers past the best one carry the part-out
    # discount — each extra item is another listing, fee, and parcel.
    #
    # "Multi-item" is judged from every description we have, not the
    # source title alone. A Vinted listing titled just "dvd movies" - ten
    # different films, counted one by one by this very pass - was ruled a
    # single product because the bare title says nothing, and its total
    # became the price of the dearest disc. The enriched title said "Lot"
    # and the summary said "collection of assorted"; either one is enough.
    summary = result.get("summary") or ""
    multi = (looks_multi_item(lot.title) or looks_multi_item(e.enriched_title)
             or looks_multi_item(summary))
    single_product = not multi and (len(keepers) + filler) > 1
    if single_product:
        best = max(keepers) if keepers else filler_max
        total = best
        lines.append(f"[single product — largest component value ${best:g} "
                     f"stands for the whole item; components are not summed]")
    else:
        bundled = round(filler_total * FILLER_REALIZATION, 2)
        if filler:
            lines.append(f"[{filler} items under ${MIN_ITEM_VALUE:g} → "
                         f"${bundled} bundled, from ${round(filler_total, 2)} summed]")
        keepers.sort(reverse=True)
        partout = round(sum(keepers[1:]) * PARTOUT_REALIZATION, 2)
        if len(keepers) > 1:
            lines.append(f"[{len(keepers) - 1} smaller keeper(s) "
                         f"×{PARTOUT_REALIZATION:g} part-out → ${partout}, "
                         f"from ${round(sum(keepers[1:]), 2)} summed]")
        total = (keepers[0] if keepers else 0.0) + partout + bundled

    protected = set(e.user_overrides or [])
    # Inspection must never replace stronger evidence with weaker: a lot
    # already priced from more real comps than the itemized pass found keeps
    # its price (and its gold status) — the breakdown is still recorded.
    # Inspecting a strong 18-comp gold item used to swap in a 0-comp AI
    # guess, which the thin-evidence rule then demoted.
    prior_comps = e.comp_count or 0
    keep_prior = (e.est_resale is not None
                  and not (e.price_source or "").startswith("itemized")
                  and prior_comps > priced)
    kept = " · kept pre-inspection price (stronger comps)" if keep_prior else ""
    # "Stronger" is judged by comp count, and count says nothing about
    # whether the comps described THIS lot. Ten loose DVDs counted at $2
    # each kept a $44 price from seven sold comps - all of them 135-to-650
    # disc bulk lots matched by an enriched title that had invented "Huge
    # Bulk Lot". When this pass has counted a multi-item lot and the prior
    # price is several times what the count adds up to, the comps were for
    # a bigger lot; the count stands.
    if (keep_prior and not single_product and len(items) >= 3 and total > 0
            and float(e.est_resale) > COUNTED_TOTAL_MAX_RATIO * total):
        keep_prior = False
        kept = (f" · pre-inspection price ${float(e.est_resale):g} from "
                f"{prior_comps} comps is {float(e.est_resale) / total:.0f}x the "
                f"counted total - comps were for a larger lot; count stands")
    if "notes" not in protected:
        head = (f"[inspected: {len(items)} items, {priced} comp-priced, "
                f"{ai_priced} AI-estimated")
        if filler:
            head += f", {filler} filler under ${MIN_ITEM_VALUE:g}"
        if skipped_lookups:
            head += f" ({skipped_lookups} not comped)"
        e.notes = f"{head}{kept}] {summary}\n" + "\n".join(lines)
    e.ai_source = "vision-itemized"
    # Vision saw the whole lot — trust its ship-tier call over the title regex.
    ship = (result.get("ship") or "").upper()
    if ship in ("EASY", "NEUTRAL", "HARD") and "logistics_ease" not in protected:
        lot.logistics_ease = ship
        _mark_ai_ship(e)
    _take_ai_weight(e, result.get("weight_lb"))
    if "est_resale" not in protected:
        if keep_prior:
            _apply_roi(lot, e)     # price stays; bid/ship may have moved
        elif total > 0:
            e.est_resale = round(total, 2)
            price_log.record(lot.id, round(total, 2), method="itemized",
                             price_source="itemized vision",
                             comp_count=priced,
                             note=f"{len(items)} items, {filler} filler")
            e.price_low = None
            e.price_high = None
            e.comp_count = priced          # real comps only — AI guesses don't count
            if single_product:
                e.price_source = (f"itemized vision (single product — largest "
                                  f"of {len(items)} components, not summed)")
            else:
                bits = [f"{priced} from comps"] if priced else []
                if ai_priced:
                    bits.append(f"{ai_priced} AI-estimated ×{AI_ESTIMATE_REALIZATION:g}")
                if len(keepers) > 1:
                    bits.append(f"part-out ×{PARTOUT_REALIZATION:g}")
                if filler:
                    bits.append(f"{filler} filler bundled ×{FILLER_REALIZATION:g}")
                sellable = priced + ai_priced
                e.price_source = (f"itemized vision ({' + '.join(bits) or 'nothing priced'}"
                                  f" — {sellable} of {len(items)} worth listing)")
            _apply_estimate_cap(lot, e)
            _apply_roi(lot, e)


# ------------------------------------------------------------------ AI calls

def _call_with_retry(make_call) -> dict | None:
    """make_call returns the model's TEXT (any provider); this parses JSON
    out of it, retrying transport and parse failures alike."""
    last: Exception | None = None
    for _ in range(MAX_ATTEMPTS):
        try:
            return _parse_json_response(make_call())
        except Exception as exc:  # noqa: BLE001
            last = exc
    logger.warning("AI call failed after %s attempts: %s", MAX_ATTEMPTS, last)
    return None


def _call_text(title: str, description: str) -> dict | None:
    return _call_with_retry(lambda: client.messages.create(
        model=MODEL,
        max_tokens=400,
        messages=[{"role": "user",
                   "content": TEXT_PROMPT.format(title=title,
                                                 description=description[:2000])}],
    ).content[0].text)


def _image_mime(image_bytes: bytes) -> str:
    """Sniff the real format from magic bytes. HiBid serves JPEG, but
    Vinted serves webp — and a mislabeled media_type is a rejected API
    call, which fail-open turns into a silently blind vision pass."""
    if image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP":
        return "image/webp"
    if image_bytes[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if image_bytes[:4] == b"GIF8":
        return "image/gif"
    return "image/jpeg"


def _vision_json(prompt: str, image_bytes: bytes | list[bytes],
                 max_tokens: int) -> dict | None:
    """One dispatcher for every image-understanding call. Provider comes
    from config: Gemini when its key is set (it identified the user's
    jewelry lots better in practice), Claude otherwise, VISION_PROVIDER to
    force either. The gold-check audit is deliberately NOT routed through
    here — a value priced by one model and audited by another is a
    genuinely independent second opinion."""
    images = image_bytes if isinstance(image_bytes, list) else [image_bytes]
    images = [i for i in images if i]
    if not images:
        return None
    mime = _image_mime(images[0])
    if config.vision_provider() == "gemini":
        return _call_with_retry(
            lambda: gemini.generate(prompt, images, max_tokens=max_tokens,
                                    mime_type=mime))
    content = [{"type": "image",
                "source": {"type": "base64",
                           "media_type": _image_mime(i),
                           "data": base64.b64encode(i).decode()}}
               for i in images]
    content.append({"type": "text", "text": prompt})
    return _call_with_retry(lambda: client.messages.create(
        model=MODEL,
        max_tokens=max_tokens,
        messages=[{"role": "user", "content": content}],
    ).content[0].text)


def _call_vision(title: str, image_bytes: bytes | list[bytes],
                 description: str = "") -> dict | None:
    images = image_bytes if isinstance(image_bytes, list) else [image_bytes]
    return _vision_json(
        VISION_PROMPT.format(title=title,
                             description=(description or "")[:1500] or "(none)",
                             photo_note=_photo_note(len(images))),
        images, max_tokens=400)


# How many photos the deliberate AI look reads. Each one costs about the
# same again in image tokens, so this is the spend dial: four covers the
# "stock photo first, real item behind it" case without paying for an
# estate lot's forty.
DEEP_IMAGE_MAX = int(os.environ.get("DEEP_IMAGE_MAX", "4"))


def lot_image_urls(lot: models.Lot, limit: int) -> list[str]:
    """The photos to show the model, best rendition first. Falls back to the
    single stored URL for a lot imported before the list was kept."""
    urls = [u for u in (lot.image_urls or []) if u]
    if not urls:
        urls = [u for u in (lot.fullsize_url, lot.hd_thumbnail_url,
                            lot.thumbnail_url) if u][:1]
    return urls[:max(1, limit)]


def _download_images(urls: list[str]) -> list[bytes]:
    """Every photo that downloads. A photo that fails is skipped, not fatal:
    three of four still beats one."""
    return [b for b in (_download_image(u) for u in urls) if b]


def _photo_note(n: int) -> str:
    if n <= 1:
        return ""
    return (f"\n\nYou are given {n} photos of the SAME lot, in listing order. "
            "The first may be a stock or catalogue image rather than the item "
            "for sale - if the later photos show a different, used, damaged or "
            "incomplete item, they are the truth and the first is marketing. "
            "Judge condition from the WORST thing any photo shows, and say in "
            "notes which photo it came from.")


def _download_image(url: str | None) -> bytes | None:
    """HiBid's CDN requires a Referer header; Anthropic's server-side fetcher
    won't send one, so we download the bytes ourselves and upload base64."""
    if not url:
        return None
    try:
        r = httpx.get(url, timeout=20.0, follow_redirects=True, headers={
            "Referer": "https://hibid.com/",
            "User-Agent": config.HIBID_USER_AGENT,
        })
        if r.status_code == 200 and len(r.content) > 1000:
            return r.content
    except Exception:
        pass
    return None


# How many regraded rows ride in one transaction. One commit for the whole
# run meant one loser: a regrade's single end-of-run commit lost a race with
# a reprice committing the same enrichment rows per-lot, and all ~1,200
# verdicts silently reverted (81 stayed wrong until a manual re-run). Small
# batches make a conflict cost one batch, not the run.
REGRADE_BATCH = int(os.environ.get("REGRADE_BATCH", "100"))


def _regrade_one(db: Session, lot: models.Lot) -> bool:
    """Regrade one lot under the current rules; True when its verdict changed."""
    e = lot.enrichment
    if e is None:
        return False
    # A full regrade loads every row up front and runs for minutes; read
    # this one fresh so a value an AI pass or audit changed meanwhile is
    # the value graded (see refresh.py, same race).
    db.refresh(e)
    # Hand-corrected PRICES are protected, but the verdict derived
    # from them still follows the current ROI target.
    before = e.roi_status
    # An identity flag is re-checked under the current rules - text
    # only, no network - so a fix to the checker reaches lots the AI has
    # locked. Only lots already flagged: this clears or narrows a flag,
    # it never raises a new one on a lot that was graded without one.
    if (getattr(e, "identity_note", None)
            and "enriched_title" not in set(e.user_overrides or [])):
        claims = pricing.invented_identifiers(
            f"{lot.title or ''} {lot.description or ''}", e.enriched_title, bolo_matcher)
        e.identity_note = ", ".join(claims)[:200] if claims else None
    # A tag from an older BOLO rule is re-checked too, so a fixed false match
    # comes off lots already on file. Like the identity flag, only lots that
    # carry a tag: this corrects or clears one, it never adds one.
    if getattr(e, "bolo_brand", None):
        apply_bolo_match(e, lot.title or "", lot.description or "",
                         set(e.user_overrides or []) | {"auth_required"})
    # A ship-rule fix reaches old lots too. An item the rules now call HARD
    # (a wheelchair, a 55" plant) is HARD whatever the AI said; otherwise the
    # AI's tier stands. One that only an older rule set also comes down to
    # EASY when the rules now say so (a sterling thimble), but no further: a
    # HARD lot isn't made parcel-sized for want of a word the rules know. A
    # tier you set by hand always stands.
    marks = set(e.user_overrides or [])
    if "logistics_ease" not in marks:
        tier = classify_logistics(lot.title or "", lot.category or "", lot.description or "")
        if tier == "HARD" or (tier == "EASY" and "logistics_ease_ai" not in marks):
            lot.logistics_ease = tier
    _apply_roi(lot, e)
    return e.roi_status != before


def _regrade_rows(db: Session, rows: list, job: str | None = None) -> tuple[int, int]:
    """The regrade loop, committing every REGRADE_BATCH rows.

    A batch whose commit fails is rolled back, LOGGED, and skipped — the
    rows keep their old verdicts and the run moves on. Returns
    (verdicts changed and committed, rows lost to failed commits)."""
    changed = lost = 0
    batch_changed = 0
    batch_start = 1
    for i, lot in enumerate(rows, 1):
        try:
            if _regrade_one(db, lot):
                batch_changed += 1
        except (orm_exc.ObjectDeletedError, orm_exc.StaleDataError,
                sa_exc.InvalidRequestError):
            # The closed-lot flush deleted it mid-run. One missing row used
            # to abort the whole job ("Instance <Lot> has been deleted") -
            # the 2026-11-30 regrade changed nothing at all. Skip it.
            pass
        if i % REGRADE_BATCH == 0 or i == len(rows):
            try:
                db.commit()
                changed += batch_changed
            except Exception as exc:  # noqa: BLE001 — a lost batch must not sink the run, or vanish
                db.rollback()
                lost += i - batch_start + 1
                logger.warning(
                    "Regrade commit failed for rows %s-%s (%s rows keep "
                    "their old verdicts): %s",
                    batch_start, i, i - batch_start + 1, exc)
            batch_changed = 0
            batch_start = i + 1
        if job and i % 200 == 0:
            jobs.update(job, current=i)
    return changed, lost


def run_regrade(resume_job_id: str | None = None) -> None:
    """Recompute ROI verdicts ONLY — no comp lookups, no AI, no network.

    Changing the target ROI doesn't change what an item is worth, just
    whether its current bid still clears the bar, so max_bid/profit/
    est_roi/roi_status are pure arithmetic over values already stored.
    Seconds, not the ~30 minutes a full reprice spends re-querying eBay.
    (Use run_reprice when the PRICING rules changed and the resale
    estimates themselves need rebuilding.)
    """
    db: Session = SessionLocal()
    # resume_job_id: the API enqueued a row and the worker claimed it, so
    # adopt that one instead of registering a second.
    job = resume_job_id or jobs.start(
        "regrade", "Re-grading items at the new ROI target")
    changed = lost = 0
    try:
        rows = (db.query(models.Lot)
                  .join(models.Enrichment)
                  .options(joinedload(models.Lot.enrichment))
                  .filter(models.Enrichment.est_resale.isnot(None))
                  .all())
        jobs.update(job, total=len(rows))
        changed, lost = _regrade_rows(db, rows, job)
        jobs.update(job, current=len(rows))
    finally:
        jobs.finish(job)
        try:
            queue_str_sweep(db)
        except Exception as exc:  # noqa: BLE001 - the regrade itself is done
            logger.warning("Could not queue the STR sweep: %s", exc)
        queue_photo_sweep(db)
        db.close()
    tail = f" — {lost} rows LOST to failed commits, see warnings" if lost else ""
    print(f"Re-grade complete: {changed} verdicts changed{tail}")


def run_audit_sweep(resume_job_id: str | None = None) -> None:
    """Second-opinion audit for every gold the checker never saw.

    Regrades and bid refreshes mint golds by pure arithmetic — no AI — so a
    lot can carry the badge without _verify_gold ever seeing it (Bacliff
    came out of a full reprice with 15 of its 19 golds unaudited). This
    sweeps them: every visible GOLD MINE in an open auction with no
    gold_check gets the same audit a fresh gold gets at enrichment.
    Idempotent — audited lots drop out of the query — so a resume after a
    deploy simply re-queries what's left."""
    db: Session = SessionLocal()
    job = resume_job_id or jobs.start("audit-golds", "Auditing unchecked golds")
    audited = 0
    candidates: list = []
    try:
        base = (db.query(models.Lot)
                  .join(models.Enrichment)
                  .options(joinedload(models.Lot.enrichment))
                  .join(models.Auction, models.Lot.auction_id == models.Auction.id)
                  .filter(models.Enrichment.gold_check.is_(None),
                          or_(models.Lot.hidden.is_(False),
                              models.Lot.hidden.is_(None)),
                          open_state.still_open(datetime.now())))
        golds = base.filter(
            models.Enrichment.roi_status == "GOLD MINE").all()
        # Promotion candidates: blocked ONLY by thin evidence, with enough
        # profit on the table to be worth half a cent. Comp-less values
        # come from the itemized vision pass; the auditor is the second
        # agreeing source the thin gate demands.
        candidates = base.filter(
            models.Enrichment.roi_status == "PASS",
            models.Enrichment.roi_reason.like("only %"),
            models.Enrichment.profit >= PROMOTE_MIN_PROFIT).all()
        rows = [(lot, False) for lot in golds] + [(lot, True)
                                                  for lot in candidates]
        jobs.update(job, total=len(rows))
        for i, (lot, is_candidate) in enumerate(rows, 1):
            if jobs.is_cancelled(job):
                print(f"Audit sweep cancelled after {i - 1} lots")
                break
            try:
                _verify_gold(db, lot, lot.enrichment, candidate=is_candidate)
                audited += 1
                if lot.enrichment.gold_check:
                    _share_quietly(db, lot, lot.enrichment)
            except Exception as exc:  # noqa: BLE001 — one lot must not stop the sweep
                logger.warning("Audit sweep failed for lot %s: %s", lot.id, exc)
            jobs.update(job, current=i, detail=(lot.title or "")[:40])
    finally:
        jobs.finish(job)
        queue_photo_sweep(db)
        db.close()
    print(f"Audit sweep complete: {audited} lots checked "
          f"({len(candidates)} thin candidates)")


def _str_sweep_query(db: Session):
    """Open, visible gold mines whose STR is missing or over a week old."""
    stale = (datetime.now(timezone.utc).replace(tzinfo=None)
             - timedelta(days=STR_RECHECK_DAYS))
    return (db.query(models.Lot)
              .join(models.Enrichment)
              .options(joinedload(models.Lot.enrichment))
              .join(models.Auction, models.Lot.auction_id == models.Auction.id)
              .filter(models.Enrichment.roi_status == "GOLD MINE",
                      or_(models.Enrichment.str_checked_at.is_(None),
                          models.Enrichment.str_checked_at < stale,
                          # A reading from an older method (_str_due).
                          models.Enrichment.str_method.is_(None),
                          models.Enrichment.str_method != sell_through.METHOD),
                      or_(models.Lot.hidden.is_(False), models.Lot.hidden.is_(None)),
                      open_state.still_open(datetime.now())))


def queue_str_sweep(db: Session) -> int:
    """Queue an STR sweep when gold mines are waiting for one. Lots turn
    gold by pure arithmetic in a regrade or bid refresh, where nothing
    calls SoldComps; this is what reaches them. Returns how many wait."""
    n = _str_sweep_query(db).count()
    if n and not jobs.has_pending("str-golds") and not jobs.has_active("str-golds"):
        jobs.enqueue("str-golds", "Checking sell-through on gold mines", total=n)
    return n


def run_str_sweep(resume_job_id: str | None = None) -> None:
    """Sell-through rate for every gold mine that has none, or a stale one.
    Idempotent: checked lots drop out of the query, so a resume after a
    deploy re-queries what's left."""
    db: Session = SessionLocal()
    job = resume_job_id or jobs.start("str-golds", "Checking sell-through on gold mines")
    checked = 0
    try:
        rows = _str_sweep_query(db).all()
        jobs.update(job, total=len(rows))
        for i, lot in enumerate(rows, 1):
            if jobs.is_cancelled(job):
                print(f"STR sweep cancelled after {i - 1} lots")
                break
            try:
                if _check_str(db, lot, lot.enrichment):
                    checked += 1
            except Exception as exc:  # noqa: BLE001 - one lot must not stop the sweep
                db.rollback()
                logger.warning("STR sweep failed for lot %s: %s", lot.id, exc)
            jobs.update(job, current=i, detail=(lot.title or "")[:40])
    finally:
        jobs.finish(job)
        db.close()
    print(f"STR sweep complete: {checked} of {len(rows)} gold mines checked")


def _photo_sweep_rows(db: Session) -> list[models.Lot]:
    """Open, visible gold mines with sold photos nobody has compared."""
    rows = (db.query(models.Lot)
              .join(models.Enrichment)
              .options(joinedload(models.Lot.enrichment))
              .join(models.Auction, models.Lot.auction_id == models.Auction.id)
              .filter(models.Enrichment.roi_status == "GOLD MINE",
                      models.Enrichment.photo_check.is_(None),
                      or_(models.Lot.hidden.is_(False), models.Lot.hidden.is_(None)),
                      open_state.still_open(datetime.now()))
              .all())
    return [lot for lot in rows if _photo_due(lot.enrichment)]


def queue_photo_sweep(db: Session) -> int:
    """Queue the photo check when gold mines are waiting for one. Never
    raises: it runs after other jobs, whose own work is already done."""
    try:
        n = len(_photo_sweep_rows(db)) if photo_check.ENABLED else 0
        if n and not jobs.has_pending("photo-golds") and not jobs.has_active("photo-golds"):
            jobs.enqueue("photo-golds", "Comparing gold mine photos with sold photos", total=n)
        return n
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        logger.warning("Could not queue the photo check: %s", exc)
        return 0


def run_photo_sweep(resume_job_id: str | None = None) -> None:
    """The photo check for every gold mine that is due one. Idempotent:
    checked lots drop out, so a resume after a deploy does what's left."""
    db: Session = SessionLocal()
    job = resume_job_id or jobs.start("photo-golds", "Comparing gold mine photos with sold photos")
    checked = 0
    rows: list = []
    # Same title and same comps in one run: one look serves them all.
    answers: dict = {}
    try:
        rows = _photo_sweep_rows(db)
        jobs.update(job, total=len(rows))
        for i, lot in enumerate(rows, 1):
            if jobs.is_cancelled(job):
                print(f"Photo check cancelled after {i - 1} lots")
                break
            title = (lot.title or "")[:40]
            try:
                e = lot.enrichment
                name = twins.title_key(lot.title)
                key = (name, json.dumps(e.comps, sort_keys=True)) if name else None
                if key in answers:
                    e.photo_check, e.photo_check_note, e.photo_labels = answers[key]
                    db.commit()
                    checked += 1
                elif _check_photos(db, lot, e):
                    checked += 1
                    if key:
                        answers[key] = (e.photo_check, e.photo_check_note, e.photo_labels)
            except Exception as exc:  # noqa: BLE001 - one lot must not stop the sweep
                db.rollback()
                logger.warning("Photo check failed for lot %s: %s", lot.id, exc)
            jobs.update(job, current=i, detail=title)
    finally:
        jobs.finish(job)
        db.close()
    print(f"Photo check complete: {checked} of {len(rows)} gold mines checked")


# How many comp lookups a re-price keeps in flight at once. The wait per lot
# is almost entirely SoldComps' own latency - its endpoint scrapes eBay live,
# 5-8s a call - so overlapping the calls is where the time is. Four in
# flight at ~5s each is well under the process-wide throttle (SOLDCOMPS_RPS).
REPRICE_CONCURRENCY = int(os.environ.get("REPRICE_CONCURRENCY", "4"))


def _plan_reprice_lot(db: Session, lot_db_id: int) -> dict:
    """Phase A of a re-price: everything that needs the session and nothing
    that needs the network. Returns what to do next for this lot."""
    lot = db.query(models.Lot).filter(models.Lot.id == lot_db_id).first()
    e = lot.enrichment if lot else None
    plan = {"lot_db_id": lot_db_id, "title": (lot.title if lot else None)}
    if e is None:
        plan["kind"] = "missing"
        return plan
    marks = set(e.user_overrides or [])
    if "est_resale" in marks:
        plan["kind"] = "override"       # never overwrite a hand-corrected price
        return plan
    if ai_done(e):
        plan["kind"] = "override"       # AI-priced: locked, never searched again
        return plan
    # Reclassify ship tier with the current regex rules — free, and ship-rule
    # fixes should reach old lots the same way pricing-rule fixes do.
    # Hand-set tiers ("logistics_ease") and AI-set tiers survive.
    if not marks & {"logistics_ease", "logistics_ease_ai"}:
        lot.logistics_ease = classify_logistics(
            lot.title or "", lot.category or "", lot.description or "")
    lot_title = lot.title or ""
    # Same guard as _enrich: an AI title that asserts an identifier the
    # listing never had is not searched on. Re-evaluated here so a lot
    # enriched before the guard existed is caught on its next re-price.
    claims = ([] if "enriched_title" in marks         # hand-set titles are authoritative
              else pricing.invented_identifiers(
                  f"{lot_title} {lot.description or ''}", e.enriched_title, bolo_matcher))
    e.identity_note = ", ".join(claims)[:200] if claims else None
    search_title = lot_title if claims else (e.enriched_title or lot_title)
    fk = funko.assess(f"{lot_title} {lot.description or ''}")
    if "enriched_title" not in marks:
        search_title = funko.search_query(search_title, fk)
    e.fraud_note = fk["note"] if fk else None
    if fk and fk["authenticator"]:
        e.auth_required = True
    plan["made_of"] = _made_of(lot, search_title)
    plan.update(title=lot_title, search_title=search_title,
                retail=pricing.retail_from_title(lot_title), marks=marks)
    if plan["retail"] is not None and plan["retail"] < pricing.RETAIL_VERIFY_MIN:
        # Cheap claim: the zero-network path stands. The halved retail
        # already carries the discount, so the stale AI verdict must not be
        # applied on top of it — a $729 shelf came back at $255 (x0.5 x0.7)
        # instead of $364. Re-read the grade from the same title.
        plan["kind"] = "title"
        plan["comps"] = pricing.price_from_title(lot_title)
        if "verdict" not in marks:
            e.verdict = pricing.condition_from_title(lot_title)
    else:
        plan["kind"] = "network"
    return plan


def _fetch_reprice_comps(plan: dict) -> dict:
    """Phase B: the network call. Runs off the main thread with NO session -
    a comp lookup walks several query variants at up to 40s each, and holding
    an open transaction through that is what starved the pool once. Expensive
    retail claims come here too; their market cross-check is a lookup."""
    if plan["retail"] is not None:
        return pricing.verified_title_price(plan["title"], plan["search_title"])
    return _look_up(plan["search_title"], plan.get("made_of"))


def _apply_reprice(db: Session, plan: dict, comps, audits: list | None = None) -> bool:
    """Phase C: write one result, on the main thread. Returns True when the
    lot was priced (or deliberately kept), False when there was nothing to
    apply - the lot vanished mid-run, or its lookup failed.

    A fresh gold needs its audit. With `audits` given, the audit's plan is
    appended there for the caller to run off-thread; without it, the audit
    runs inline."""
    lot = db.query(models.Lot).filter(models.Lot.id == plan["lot_db_id"]).first()
    e = lot.enrichment if lot else None
    if e is None:
        return False            # deleted while we were off querying comps
    if plan["kind"] == "network" and plan["retail"] is not None \
            and "verdict" not in plan["marks"]:
        e.verdict = pricing.condition_from_title(plan["title"])
    if comps is None:
        return False
    search_title = plan["search_title"]
    prior_resale = e.est_resale
    mult = CONDITION_MULTIPLIER.get(e.verdict, 1.0)
    # No AI title means the AI never looked at this lot: this is the
    # comps-only first pass, searched on the auction house's own title.
    # The value it produces carries no condition judgement, and the later
    # AI pass still owes it one - so say so on the row, and keep the
    # status pending so that pass still knows to come.
    raw_title = not e.enriched_title
    if not comps["est_resale"] and e.est_resale is not None:
        # Same guard as the comps block in _enrich, for the same reason:
        # every failure path in lookup_comps returns this shape, and a bulk
        # re-price during an outage would erase every value it touched.
        price_log.record(
            lot.id, None, method="empty", chosen=False,
            note=(f"reprice lookup returned nothing; kept "
                  f"${float(e.est_resale):.2f} "
                  f"({e.price_source or 'unknown source'})"),
            query=search_title)
    else:
        e.est_resale = (round(float(comps["est_resale"]) * mult, 2)
                        if comps["est_resale"] else None)
        e.price_low = (round(float(comps["price_low"]) * mult, 2)
                       if comps["price_low"] else None)
        e.price_high = (round(float(comps["price_high"]) * mult, 2)
                        if comps["price_high"] else None)
        e.comp_count = comps["comp_count"]
        e.price_source = comps["price_source"]
        if raw_title and e.price_source:
            e.price_source += " · raw title, no AI"
        if e.est_resale is not None:
            price_log.record(lot.id, float(e.est_resale),
                             method="comps" if raw_title else "reprice",
                             price_source=e.price_source,
                             comp_count=e.comp_count, query=search_title)
        _set_comps(e, comps.get("comps") or None)
        e.comp_query = comps.get("comp_query")
        if mult != 1.0 and comps["price_source"]:
            e.price_source += f" ×{mult:g} condition"
        _apply_estimate_cap(lot, e)
    # A changed value voids its old audit — the check certified a number
    # that no longer exists.
    if str(prior_resale) != str(e.est_resale):
        e.gold_check = None
        e.gold_check_note = None
    _apply_roi(lot, e)
    db.commit()
    # The one model spend in reprice: fresh golds get their second opinion
    # (~half a cent each).
    if audits is not None:
        audit = _audit_plan(lot, e)
        if audit is not None:
            audits.append(audit)
        _share_quietly(db, lot, e)
        return True
    try:
        _verify_gold(db, lot, e)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Gold check failed for lot %s: %s", plan["lot_db_id"], exc)
    try:
        _check_str(db, lot, e)
    except Exception as exc:  # noqa: BLE001
        logger.warning("STR check failed for lot %s: %s", plan["lot_db_id"], exc)
    _share_quietly(db, lot, e)
    return True


def _apply_twin(db: Session, plan: dict) -> bool:
    """A re-price follower: copy the same-title lot this run already
    priced. False when that lot came away with nothing to copy."""
    lot = db.query(models.Lot).filter(models.Lot.id == plan["lot_db_id"]).first()
    src = db.query(models.Lot).filter(models.Lot.id == plan["leader"]).first()
    e = lot.enrichment if lot else None
    src_e = src.enrichment if src else None
    if e is None or src_e is None or src_e.est_resale is None:
        return False
    _copy_from_twin(lot, e, src, src_e)
    db.commit()
    return True


def _settle_audit(db: Session, plan: dict, result: dict | None) -> None:
    """Write an off-thread audit's verdict, if it still applies: the lot is
    still there, nothing audited it meanwhile, and the value it judged is
    the value on the row."""
    if result is None:
        return
    lot = db.query(models.Lot).filter(models.Lot.id == plan["lot_db_id"]).first()
    e = lot.enrichment if lot else None
    if e is None or e.gold_check or str(e.est_resale) != str(plan["est_resale"]):
        return
    try:
        _apply_audit(db, lot, e, result, candidate=plan["candidate"])
    except Exception as exc:  # noqa: BLE001
        logger.warning("Gold check failed for lot %s: %s", plan["lot_db_id"], exc)
        db.rollback()
        return
    _share_quietly(db, lot, e)


def _inspect_priced(db: Session, job_id: str, lot_db_ids: list[int]) -> int:
    """The second half of "Price and inspect": AI for every lot this run
    left with a value. Returns how many were queued.

    The job's row is locked while they are queued. A Stop pressed at this
    moment either got here first, and nothing is queued, or waits for the
    commit and then finds the lots to take off (routers/enrichment.stop_run)."""
    from ..services import ai_queue
    from ..services.spend_scope import _worth_pricing
    row = (db.query(models.Job).filter(models.Job.id == job_id)
             .populate_existing().with_for_update().first())
    if row is None or row.cancelled:
        db.rollback()
        return 0
    priced = {r[0] for r in
              db.query(models.Lot.id).join(models.Enrichment)
                .filter(models.Lot.id.in_(lot_db_ids), _worth_pricing(),
                        models.Enrichment.est_resale.isnot(None), ~ai_done_sql(),
                        # Still winnable at a profit. The page's filters hide
                        # the rest, so nobody would have pressed inspect on
                        # them: 95 of 118 lots at one jewelry sale.
                        models.Enrichment.max_bid > 0,
                        models.Enrichment.max_bid >= func.coalesce(
                            models.Lot.next_bid, models.Lot.current_bid, 0))}
    queued, _ = ai_queue.queue(db, [i for i in lot_db_ids if i in priced])
    db.commit()
    return len(queued)


def run_reprice(lot_db_ids: list[int], resume_job_id: str | None = None) -> None:
    """Recompute comps + ROI for already-enriched lots, reusing the AI title
    and verdict we already paid for.

    Lots are handled in batches of REPRICE_CONCURRENCY: plan them on the
    session, commit, fetch their comps concurrently with no session held,
    then apply the results in order. Only the network fans out; every
    database write stays on this thread. Cancellation is checked per batch.

    The gold audit is the other network wait, and it used to run inline,
    one lot at a time, after the batch's comps were written. Now a batch's
    audits are handed to the pool and their verdicts written after the NEXT
    batch's comps come back - so the model calls overlap each other and the
    following lookups. A verdict that lands after the value moved on is
    dropped (_settle_audit), and a lot whose audit is still in flight when
    the run stops simply has no gold_check yet, which the next sweep reads
    as "audit me" - the same fail-open the audit always had.

    Pricing rules change (realization factor, condition multipliers, comp
    filters) far more often than an item's identity does — this applies them
    without spending anything on the model again.

    The full id list is persisted on the job row and `current` is the resume
    checkpoint: a deploy mid-run leaves the row behind, and startup calls back
    in with resume_job_id to continue where it stopped. Repricing is
    idempotent, so the one lot in flight at the kill just runs twice.
    """
    db: Session = SessionLocal()
    if resume_job_id:
        job = resume_job_id
        row = jobs.get(job)
        start_at = (row or {}).get("current") or 0
    else:
        # Soonest-closing first (services/closing_order). Only on a fresh
        # run: a resumed one keeps the order its checkpoint counts through.
        from ..services import closing_order
        lot_db_ids = closing_order.by_db_id(db, lot_db_ids)
        job = jobs.start("reprice", "Re-pricing lots with current comp rules",
                         total=len(lot_db_ids), payload={"lot_ids": lot_db_ids})
        start_at = 0
    repriced = skipped = 0
    width = max(1, REPRICE_CONCURRENCY)
    # First lot of each title in this run: the one that gets looked up.
    # Later same-title lots are copied from it (services/twins.py).
    title_leader: dict[str, int] = {}
    # Wide enough for a batch of lookups and a batch of audits at once.
    pool = ThreadPoolExecutor(max_workers=width * 2)
    pending_audits: list[tuple[dict, object]] = []

    def settle_pending():
        for audit, fut in pending_audits:
            try:
                verdict = fut.result()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Gold check failed for lot %s: %s", audit["lot_db_id"], exc)
                verdict = None
            _settle_audit(db, audit, verdict)
        pending_audits.clear()

    try:
        i = start_at
        while i < len(lot_db_ids):
            if jobs.is_cancelled(job):
                print(f"Reprice cancelled after {i} lots")
                break
            # Re-read the persisted list so a reorder made from the Queue
            # view while this is running reaches the work still to come.
            # The list was only ever read once, at the call, which meant a
            # reorder sat in the payload doing nothing until a resume. The
            # length guard is the safety: a payload that has lost entries
            # must not silently truncate the run.
            fresh = ((jobs.get(job) or {}).get("payload") or {}).get("lot_ids")
            if isinstance(fresh, list) and len(fresh) == len(lot_db_ids):
                lot_db_ids = fresh
            batch = lot_db_ids[i:i + width]

            # --- A. plan on the session; no network yet
            plans = []
            for lot_db_id in batch:
                try:
                    plans.append(_plan_reprice_lot(db, lot_db_id))
                except Exception as exc:  # noqa: BLE001 — one bad lot must not stop the run
                    logger.warning("Reprice failed for lot %s: %s", lot_db_id, exc)
                    db.rollback()
                    plans.append({"lot_db_id": lot_db_id, "title": None, "kind": "failed"})
            # One lookup per title: a later lot with a title already in this
            # run waits for that lot's result instead of searching again.
            for p in plans:
                if p["kind"] not in ("network", "title"):
                    continue
                key = twins.title_key(p.get("title"))
                if key is None:
                    continue
                if key in title_leader:
                    p["kind"], p["leader"] = "twin", title_leader[key]
                else:
                    title_leader[key] = p["lot_db_id"]
            # Hand the connection back before going out to the network.
            db.commit()

            # --- B. fetch comps concurrently, with no session held; the
            # previous batch's audits are still running alongside
            results = {}
            network = [p for p in plans if p["kind"] == "network"]
            futures = {pool.submit(_fetch_reprice_comps, p): p["lot_db_id"]
                       for p in network}
            for fut, lot_db_id in futures.items():
                try:
                    results[lot_db_id] = fut.result()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Reprice lookup failed for lot %s: %s",
                                   lot_db_id, exc)
                    results[lot_db_id] = None

            # --- C. apply in order, one checkpoint per lot
            audits: list[dict] = []
            for plan in plans:
                i += 1
                lot_db_id = plan["lot_db_id"]
                if plan["kind"] == "override":
                    skipped += 1
                elif plan["kind"] == "twin":
                    try:
                        if _apply_twin(db, plan):
                            repriced += 1
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("Reprice failed for lot %s: %s", lot_db_id, exc)
                        db.rollback()
                elif plan["kind"] in ("title", "network"):
                    comps = (plan.get("comps") if plan["kind"] == "title"
                             else results.get(lot_db_id))
                    try:
                        if _apply_reprice(db, plan, comps, audits):
                            repriced += 1
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("Reprice failed for lot %s: %s", lot_db_id, exc)
                        db.rollback()
                # `current` must advance on every lot — skipped, missing and
                # failed ones included — because it's the resume checkpoint,
                # not just the progress bar.
                jobs.update(job, current=i,
                            detail=(plan.get("title") or "")[:40] or None)

            # --- D. write last batch's verdicts, send this batch's audits out
            settle_pending()
            db.commit()
            pending_audits = [(a, pool.submit(_audit_call, a)) for a in audits]
        settle_pending()
        if ((jobs.get(job) or {}).get("payload") or {}).get("then_inspect"):
            n = _inspect_priced(db, job, lot_db_ids)
            print(f"Reprice queued {n} lots for AI inspection")
    finally:
        pool.shutdown(wait=True)
        jobs.finish(job)
        queue_photo_sweep(db)
        db.close()
    print(f"Reprice complete: {repriced} updated, {skipped} kept (hand-corrected)")


def run_ship_analysis(auction_ids: list[int], resume_job_id: str | None = None) -> None:
    """AI-read each auction's shipping info + terms and store a rough
    per-item shipping cost estimate and a one-line policy summary.

    Takes auction ids, not pre-fetched texts: the worker pulls the
    shipping/terms blobs from HiBid itself (this is a sync thread with no
    running event loop, so asyncio.run is safe). That keeps the enqueueing
    request fast, keeps the job's persisted payload small, and lets a resumed
    run re-fetch texts for just the auctions it hasn't done yet. The id list
    rides the job row; `current` is the resume checkpoint. Auctions with no
    text at all get a summary without an AI call.
    """
    db: Session = SessionLocal()
    if resume_job_id:
        job = resume_job_id
        row = jobs.get(job)
        start_at = (row or {}).get("current") or 0
    else:
        job = jobs.start("ship-analysis", "Reading shipping terms per auction",
                         total=len(auction_ids),
                         payload={"auction_ids": auction_ids})
        start_at = 0
    analyzed = no_info = unfetched = 0
    # Auctions whose per-item estimate actually moved. Only their lots
    # need re-costing, so a run that learns nothing new costs nothing.
    changed_auctions: list[int] = []
    try:
        remaining = auction_ids[start_at:]
        auctions = {a.id: a for a in
                    db.query(models.Auction)
                      .filter(models.Auction.id.in_(remaining)).all()} if remaining else {}
        hibid_ids = [a.hibid_id for a in auctions.values() if a.hibid_id]
        meta: dict[int, dict] = {}
        if hibid_ids:
            jobs.update(job, label="Fetching shipping terms from HiBid…")

            async def _fetch_meta():
                async with httpx.AsyncClient() as http:
                    return await hibid.fetch_auction_meta(http, hibid_ids)

            meta = asyncio.run(_fetch_meta())
            jobs.update(job, label="Reading shipping terms per auction")

        for i, auction_id in enumerate(remaining, start_at + 1):
            if jobs.is_cancelled(job):
                print(f"Shipping analysis cancelled after {i - 1} auctions")
                break
            auction = auctions.get(auction_id)
            if not auction:
                jobs.update(job, current=i)
                continue
            m = meta.get(auction.hibid_id)
            if m is None:
                # The fetch brought nothing back for this auction. That is
                # NOT the same as the house posting nothing, and recording it
                # as such is worse than recording nothing: ship_analyzed_at
                # would be set, the default filter skips analysed auctions,
                # and the wrong answer becomes permanent without force=true.
                # A whole run once wrote "No shipping details posted" over
                # 146 auctions whose terms pages were perfectly readable.
                unfetched += 1
                jobs.update(job, current=i, detail=(auction.name or "")[:40])
                continue
            ship_text = (m.get("ship_text") or "").strip()
            terms_text = (m.get("terms_text") or "").strip()
            was = (auction.ship_cost_estimate, auction.ship_freight_estimate)
            try:
                if not ship_text and not terms_text:
                    auction.ship_summary = "No shipping details posted"
                    auction.ship_cost_estimate = None
                    auction.ship_freight_estimate = None
                    auction.ships_to_us = shipping.resolve(auction.state, "", "", None)
                    no_info += 1
                else:
                    result = _call_with_retry(lambda: client.messages.create(
                        model=MODEL,
                        max_tokens=300,
                        messages=[{"role": "user",
                                   "content": SHIPPING_PROMPT.format(
                                       ship_text=ship_text[:4000] or "(none posted)",
                                       terms_text=terms_text[:6000] or "(none posted)")}],
                    ).content[0].text)
                    if result is None:
                        raise RuntimeError("shipping AI call failed")
                    cost = result.get("cost_estimate")
                    auction.ship_cost_estimate = (round(float(cost), 2)
                                                  if isinstance(cost, (int, float)) else None)
                    freight = result.get("freight_estimate")
                    auction.ship_freight_estimate = (round(float(freight), 2)
                                                     if isinstance(freight, (int, float))
                                                     else None)
                    auction.ship_summary = (result.get("summary") or "")[:500] or None
                    auction.ships_to_us = shipping.resolve(
                        auction.state, ship_text, terms_text, result)
                    analyzed += 1
                auction.ship_analyzed_at = datetime.now(timezone.utc).replace(tzinfo=None)
                db.commit()
                if (auction.ship_cost_estimate,
                        auction.ship_freight_estimate) != was:
                    changed_auctions.append(auction.id)
            except Exception as exc:  # noqa: BLE001 — one bad auction must not stop the run
                logger.warning("Shipping analysis failed for auction %s: %s",
                               auction_id, exc)
                db.rollback()
            # `current` advances on every auction — it's the resume checkpoint.
            jobs.update(job, current=i, detail=(auction.name or "")[:40])
        # Spend what was just read. Reading an auction's terms and then
        # costing its lots at the $15 default is what this job did for its
        # whole life: the estimate was stored and nothing ever looked at it.
        # Re-costing is arithmetic over numbers already on file - no network,
        # no AI - so it runs here rather than asking for a second job.
        #
        # Every priced lot of a changed sale, not only the ones a user ticked:
        # they are all mis-costed by the same amount, and leaving the rest
        # wrong would mean the same sale showing two different shipping
        # assumptions side by side.
        recosted = lost = 0
        if changed_auctions:
            jobs.update(job, label="Re-costing lots at the shipping just read")
            rows = (db.query(models.Lot)
                      .join(models.Enrichment)
                      .options(joinedload(models.Lot.enrichment),
                               joinedload(models.Lot.auction))
                      .filter(models.Lot.auction_id.in_(changed_auctions),
                              models.Enrichment.est_resale.isnot(None))
                      .all())
            recosted, lost = _regrade_rows(db, rows)
            print(f"Re-costed {len(rows)} lots across {len(changed_auctions)} "
                  f"sales: {recosted} verdicts changed"
                  + (f", {lost} LOST to failed commits" if lost else ""))
    finally:
        jobs.finish(job)
        db.close()
    tail = (f", {unfetched} LEFT UNREAD — their terms never arrived, so they "
            f"stay unanalysed and the next run retries them" if unfetched else "")
    print(f"Shipping analysis complete: {analyzed} read, "
          f"{no_info} had no info posted{tail}")
