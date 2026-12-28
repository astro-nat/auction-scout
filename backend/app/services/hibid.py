"""HiBid GraphQL scraper — auction discovery, per-auction meta, lot harvesting.

Ported from the Streamlit prototype's pass1.py, minus pandas/Streamlit. Everything
here is unauthenticated: HiBid's public graphql endpoint serves discovery, auction
terms, and full lot listings without a login.

Load-bearing API facts (learned the hard way in the prototype):
- LotSearch's `pageNumber` is a SIBLING of `input`, not a field inside it, and page
  size is server-fixed at 100. The old pageSize/pageIndex fields 400 out.
- Server caps pagination at page 100 (10k lots/auction).
- `buyerPremiumRate` == 1 means "not filled in", NOT "no premium" — parse the free
  text instead, and only trust the rate when > 1.
- `category` on a lot may be a list of dicts, a single dict, or None.
- Effective bid = max(highBid, minBid): zero-bid lots carry cost in minBid.
- HiBid's CDN requires `Referer: https://hibid.com/` on image downloads.
- LotSearch with a NONEXISTENT auctionId does not error — it silently returns
  a global/unfiltered lot feed (paged up to the 10k cap). fetch_lots guards
  against this by confirming the event exists via auctionMap first.
"""

import asyncio
import logging
import math
import re
from datetime import datetime, timedelta
from typing import Any, Optional

import httpx

from .. import config
from . import metal

logger = logging.getLogger(__name__)

GRAPHQL_URL = "https://hibid.com/graphql"
LOT_PAGE_SIZE = 100      # server-fixed
MAX_LOT_PAGES = 100      # server cap
AUCTION_BATCH = 20       # concurrent auctions per gather
META_CHUNK = 50          # eventIds per AuctionMeta call
MAX_LOT_IMAGES = 8       # photos kept per lot; a guard against estate lots

HEADERS = {
    "User-Agent": config.HIBID_USER_AGENT,
    "Accept": "application/json",
    "Content-Type": "application/json",
    "Origin": "https://hibid.com",
    "Referer": "https://hibid.com/",
}

# HiBid's filter vocabulary — probed against the live auctionMap endpoint
# (their UI shows more statuses, but these are what this query accepts).
AUCTION_TYPES = {"ALL", "ONLINE", "WEBCAST", "ABSENTEE", "LISTING"}
STATUSES = {"ALL", "OPEN", "CLOSING", "HOT", "CLOSED"}

CATEGORY_TREE_QUERY = """
query { categoryTree(input: {}) { id categoryName children { id categoryName } } }
"""

_category_cache: list | None = None


async def fetch_categories() -> list[dict]:
    """HiBid's top-level category tree (17 categories), cached per process."""
    global _category_cache
    if _category_cache is not None:
        return _category_cache
    async with httpx.AsyncClient() as client:
        data = await _graphql(client, None, CATEGORY_TREE_QUERY, {})
    _category_cache = [
        {"id": c["id"], "name": c["categoryName"]}
        for c in data.get("categoryTree") or []
    ]
    return _category_cache


AUCTION_MAP_QUERY = """
query AuctionMap($zip: String, $miles: Int, $searchText: String, $categoryId: CategoryId, $filter: AuctionLotFilter, $status: AuctionLotStatus, $eventIds: [Int!] = null) {
  auctionMap(
    input: {zip: $zip, miles: $miles, searchText: $searchText, category: $categoryId, filter: $filter, status: $status, eventIds: $eventIds}
  ) {
    mapMarkers {
      auction {
        id eventName auctioneer { id name __typename } lotCount geoLong geoLat
        eventAddress eventCity eventZip eventState eventDateBegin eventDateInfo eventDateEnd __typename
      } __typename
    } __typename
  }
}
"""

AUCTION_META_QUERY = """
query AuctionMeta($eventIds: [Int!]) {
  auctionMap(input: {zip: "", miles: 0, searchText: "", category: -1, filter: ALL, status: ALL, eventIds: $eventIds}) {
    mapMarkers { auction { id buyerPremium buyerPremiumRate shippingAndPickupInfo termsAndConditions } }
  }
}
"""

AUCTION_PICKUP_QUERY = """
query AuctionPickup($eventIds: [Int!]) {
  auctionMap(input: {zip: "", miles: 0, searchText: "", category: -1, filter: ALL, status: ALL, eventIds: $eventIds}) {
    mapMarkers { auction { id checkoutDateInfo eventAddress eventCity eventState eventZip } }
  }
}
"""

AUCTION_LOCATION_QUERY = """
query AuctionLocation($eventIds: [Int!]) {
  auctionMap(input: {zip: "", miles: 0, searchText: "", category: -1, filter: ALL, status: ALL, eventIds: $eventIds}) {
    mapMarkers { auction { id geoLat geoLong eventAddress } }
  }
}
"""

EVENT_EXISTS_QUERY = """
query EventExists($eventIds: [Int!]) {
  auctionMap(input: {zip: "", miles: 0, searchText: "", category: -1, filter: ALL, status: ALL, eventIds: $eventIds}) {
    mapMarkers { auction { id } }
  }
}
"""

LOT_SEARCH_QUERY = """
query LotSearch($auctionId: Int!, $pageNumber: Int!, $searchText: String!, $category: CategoryId) {
  lotSearch(input: {auctionId: $auctionId, searchText: $searchText, category: $category}, pageNumber: $pageNumber) {
    pagedResults {
      totalCount pageNumber
      results {
        id lotNumber lead description estimate
        category { categoryName }
        lotState { highBid minBid bidCount status timeLeft }
        pictures { thumbnailLocation hdThumbnailLocation fullSizeLocation }
        shippingOffered
      }
    }
  }
}
"""

_SHIP_KILLERS_RE = re.compile(config.SHIP_KILLERS, re.IGNORECASE)
_BULKY_ITEMS_RE = re.compile(config.BULKY_ITEMS, re.IGNORECASE)
_MAILBOX_RE = re.compile(config.MAILBOX_WINNERS, re.IGNORECASE)
_CLOTHING_RE = re.compile(config.CLOTHING, re.IGNORECASE)
_PICKUP_ONLY_RE = re.compile(r"local pickup only|pickup only|no shipping", re.IGNORECASE)
_COND_SHIP_RE = re.compile(
    r"not available on all lots|contact .{0,30}prior to bidding|do not assume all items",
    re.IGNORECASE,
)


class HibidEventNotFound(RuntimeError):
    """The requested HiBid event id doesn't exist. Raised instead of fetching,
    because LotSearch on a bad id returns the GLOBAL lot feed, not an error —
    importing that would attach thousands of unrelated lots to the auction."""


async def _graphql(client: httpx.AsyncClient, operation: str, query: str,
                   variables: dict) -> dict:
    """POST one GraphQL op with the prototype's escalating-timeout retry ladder —
    a single 100-lot page with heavy descriptions can blow the base timeout."""
    last_exc: Exception | None = None
    for attempt, (mult, backoff) in enumerate([(1, 1.5), (2, 3.0), (3, 0)], 1):
        try:
            resp = await client.post(
                GRAPHQL_URL,
                json={"operationName": operation, "query": query, "variables": variables},
                headers=HEADERS,
                timeout=config.HIBID_TIMEOUT_SECONDS * mult,
            )
            if resp.status_code != 200:
                # HiBid 400 bodies explain the problem — surface them, don't swallow
                raise RuntimeError(f"HiBid {operation} HTTP {resp.status_code}: {resp.text[:500]}")
            data = resp.json()
            if data.get("errors"):
                raise RuntimeError(f"HiBid {operation} GraphQL error: {data['errors'][:2]}")
            return data["data"]
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            last_exc = exc
            if backoff:
                await asyncio.sleep(backoff)
    raise RuntimeError(f"HiBid {operation} failed after 3 attempts: {last_exc}")


# --------------------------------------------------------------- discovery

def _parse_event_end(auction: dict) -> Optional[datetime]:
    """eventDateEnd may be null or date-only; enrich the time-of-day from
    eventDateInfo's 'h:mm AM/PM' token, else assume end of day.

    HiBid serves these in the auction's LOCAL time (the info text says
    "6:00 pm CST") with no timezone field, while the server clock is UTC —
    comparing them raw made every auction look closed FIVE HOURS early,
    and the auto-flush once deleted a still-open auction over it. Times
    are interpreted as US Central (this tool's sourcing region) and stored
    as naive UTC, the same convention as every other timestamp here.
    """
    from zoneinfo import ZoneInfo
    raw = auction.get("eventDateEnd")
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None
    if dt.hour == 0 and dt.minute == 0:
        info = auction.get("eventDateInfo") or ""
        m = re.search(r"(\d{1,2}):(\d{2})\s*(AM|PM)", info, re.IGNORECASE)
        if m:
            hour = int(m.group(1)) % 12 + (12 if m.group(3).upper() == "PM" else 0)
            dt = dt.replace(hour=hour, minute=int(m.group(2)))
        else:
            dt = dt.replace(hour=23, minute=59)
    return (dt.replace(tzinfo=ZoneInfo("America/Chicago"))
              .astimezone(ZoneInfo("UTC")).replace(tzinfo=None))


async def discover_auctions(zip_code: str | None = None,
                            radius_miles: int | None = None,
                            closing_within_days: int | None = None,
                            include_nationwide: bool = False,
                            search_text: str = "",
                            category_id: int = -1,
                            auction_type: str = "ALL",
                            status: str = "OPEN") -> list[dict]:
    """Find auctions matching HiBid's own search filters (keyword, category,
    auction type, status) near a zip — or anywhere with radius_miles=-1.
    Returns a list of auction dicts ready to persist."""
    zip_code = zip_code or config.SOURCING_ZIP
    radius_miles = radius_miles if radius_miles is not None else config.SOURCING_RADIUS_MILES
    closing_within = closing_within_days if closing_within_days is not None else config.CLOSING_WITHIN_DAYS
    auction_type = auction_type if auction_type in AUCTION_TYPES else "ALL"
    status = status if status in STATUSES else "OPEN"

    async with httpx.AsyncClient() as client:
        if radius_miles == -1:  # HiBid's "Anywhere"
            calls = [("nationwide", {"zip": "", "miles": 0})]
        else:
            calls = [("local", {"zip": zip_code, "miles": radius_miles})]
            if include_nationwide:
                calls.append(("nationwide", {"zip": "", "miles": 0}))

        results: list[dict] = []
        seen_ids: set[int] = set()
        cutoff = datetime.now() + timedelta(days=closing_within)

        for source_tag, geo in calls:
            variables = {**geo, "searchText": search_text or "",
                         "categoryId": category_id if category_id else -1,
                         "filter": auction_type, "status": status, "eventIds": None}
            data = await _graphql(client, "AuctionMap", AUCTION_MAP_QUERY, variables)
            markers = (data.get("auctionMap") or {}).get("mapMarkers") or []
            for marker in markers:
                a = marker.get("auction") or {}
                aid = a.get("id")
                if not aid or aid in seen_ids:
                    continue
                closing = _parse_event_end(a)
                # unresolvable closing dates are KEPT — err on inclusion
                if closing and closing > cutoff:
                    continue
                seen_ids.add(aid)
                results.append({
                    "hibid_id": aid,
                    "name": a.get("eventName") or f"Auction {aid}",
                    "auctioneer": (a.get("auctioneer") or {}).get("name"),
                    # HiBid's company id — the number in
                    # hibid.com/company/149798/budget-barn. Stored so a
                    # favourited house keeps matching when it renames itself.
                    "auctioneer_id": (a.get("auctioneer") or {}).get("id"),
                    "lot_count": a.get("lotCount"),
                    "city": a.get("eventCity"),
                    "state": a.get("eventState"),
                    "zip": a.get("eventZip"),
                    "address": a.get("eventAddress"),
                    "geo_lat": a.get("geoLat"),
                    "geo_lng": a.get("geoLong"),
                    "closing_date": closing,
                    "source": "Local Pickup" if source_tag == "local" else "Ship",
                    "source_url": f"https://hibid.com/auction/{aid}",
                })
        # nationwide sorted last / by date; None-safe key
        results.sort(key=lambda r: (r["source"] != "Local Pickup",
                                    r["closing_date"] or datetime.max))
        return results


# --------------------------------------------------------- commercial terms

def _parse_buyer_premium(meta: dict) -> Optional[float]:
    """Extract the buyer-premium multiplier (1.15 = 15%) from an auction's meta.
    Precedence: explicit 'no premium' text → free text % → rate>1 → terms text
    near the phrase 'buyer's premium' → None (caller falls back to config)."""
    text = (meta.get("buyerPremium") or "")
    if re.search(r"no buyer'?s? premium", text, re.IGNORECASE):
        return 1.0
    m = re.search(r"(\d{1,2}(?:\.\d+)?)\s*%", text)
    if m and 0 < float(m.group(1)) <= 50:
        return 1 + float(m.group(1)) / 100
    rate = meta.get("buyerPremiumRate")
    if isinstance(rate, (int, float)) and rate > 1:
        return float(rate) if rate < 2 else 1 + float(rate) / 100
    terms = meta.get("termsAndConditions") or ""
    for m in re.finditer(r"(\d{1,2}(?:\.\d+)?)\s*%", terms):
        window = terms[max(0, m.start() - 45):m.end() + 45].lower()
        if "premium" in window and 0 < float(m.group(1)) <= 50:
            return 1 + float(m.group(1)) / 100
    return None


async def fetch_pickup(client: httpx.AsyncClient, hibid_ids: list[int]) -> dict[int, dict]:
    """Pickup instructions and street address per auction. HiBid calls the
    pickup text checkoutDateInfo ("Pick up by appointment on FRIDAY or
    SATURDAY ..."). Failures degrade to {} for that chunk, never raise."""
    out: dict[int, dict] = {}
    for i in range(0, len(hibid_ids), META_CHUNK):
        chunk = hibid_ids[i:i + META_CHUNK]
        try:
            data = await _graphql(client, "AuctionPickup", AUCTION_PICKUP_QUERY,
                                  {"eventIds": chunk})
        except Exception as exc:
            logger.warning("AuctionPickup failed for chunk %s: %s", chunk[:3], exc)
            continue
        for marker in (data.get("auctionMap") or {}).get("mapMarkers") or []:
            a = marker.get("auction") or {}
            out[a["id"]] = {
                "pickup_info": (a.get("checkoutDateInfo") or "").replace("\r\n", "\n").strip(),
                "address": a.get("eventAddress"),
                "city": a.get("eventCity"),
                "state": a.get("eventState"),
                "zip": a.get("eventZip"),
            }
    return out


async def fetch_auction_meta(client: httpx.AsyncClient, hibid_ids: list[int]) -> dict[int, dict]:
    """Per-auction premium multiplier + shipping hints. Failures degrade to {},
    never raise — callers fall back to config defaults."""
    out: dict[int, dict] = {}
    for i in range(0, len(hibid_ids), META_CHUNK):
        chunk = hibid_ids[i:i + META_CHUNK]
        try:
            data = await _graphql(client, "AuctionMeta", AUCTION_META_QUERY,
                                  {"eventIds": chunk})
        except Exception as exc:
            logger.warning("AuctionMeta failed for chunk %s: %s", chunk[:3], exc)
            continue
        for marker in (data.get("auctionMap") or {}).get("mapMarkers") or []:
            a = marker.get("auction") or {}
            ship_text = a.get("shippingAndPickupInfo") or ""
            out[a["id"]] = {
                "premium_mult": _parse_buyer_premium(a),
                "cond_ship": bool(_COND_SHIP_RE.search(ship_text)),
                # Raw text for the AI shipping-cost analysis — the fee
                # schedule usually hides in one of these two blobs.
                "ship_text": ship_text,
                "terms_text": a.get("termsAndConditions") or "",
            }
    return out


async def fetch_locations(hibid_ids: list[int]) -> dict[int, dict]:
    """Where each auction is: {hibid_id: {geo_lat, geo_lng, address}}.

    For auctions the app already holds but never saw in a scan (imported
    by link, or imported before locations were kept) - the scan is the only
    other place coordinates arrive. Failures degrade to a partial result.
    """
    out: dict[int, dict] = {}
    async with httpx.AsyncClient() as client:
        for i in range(0, len(hibid_ids), META_CHUNK):
            chunk = hibid_ids[i:i + META_CHUNK]
            try:
                data = await _graphql(client, "AuctionLocation", AUCTION_LOCATION_QUERY,
                                      {"eventIds": chunk})
            except Exception as exc:  # noqa: BLE001
                logger.warning("AuctionLocation failed for chunk %s: %s", chunk[:3], exc)
                continue
            for marker in (data.get("auctionMap") or {}).get("mapMarkers") or []:
                a = marker.get("auction") or {}
                if a.get("id") is not None:
                    out[a["id"]] = {"geo_lat": a.get("geoLat"), "geo_lng": a.get("geoLong"),
                                    "address": a.get("eventAddress")}
    return out


# ----------------------------------------------------------------- lots

def _lot_category(raw: Any) -> Optional[str]:
    """category is polymorphic: list of dicts, single dict, or None."""
    if isinstance(raw, list):
        raw = raw[0] if raw else None
    if isinstance(raw, dict):
        return raw.get("categoryName")
    return None


# The house's own "Dimensions:" line. Anything 4 ft or longer doesn't go in a
# parcel: a 55" faux bamboo plant, 92" fishing rods, a 57" floor lamp all
# graded NEUTRAL on their titles (#660 audit). Only the dimensions line is
# read - the rest of a description is boilerplate - and only up to the next
# field ("-Material/Brand: ...").
BULKY_INCHES = 48
# Stored descriptions keep HiBid's "\r\n" between fields, so a line break
# ends the line as surely as the next "-Field:" does.
_DIMENSIONS_RE = re.compile(r"dimensions?\s*:([^*\r\n]{0,160}?)(?:\s[-*][A-Z]|[\r\n]|$)",
                            re.IGNORECASE)
# A number of inches, fractions included: 14, 6.5, 6-3/8, 6 3/8, 7/8. Without
# the fractions "6-3/8" read as 8 inches - a 6" hole saw too big to mail.
_INCHES_RE = re.compile(
    r"(?<![\d/.])((?:\d+[- ])?\d+/\d+|\d+(?:\.\d+)?)\s*(?:\"|”|''|in\b|inch(?:es)?\b)",
    re.IGNORECASE)


def _inches(token: str) -> float:
    """"6-3/8" -> 6.375, "7/8" -> 0.875, "14" -> 14.0."""
    whole, _, frac = token.replace(" ", "-").rpartition("-")
    if "/" in frac:
        num, den = frac.split("/")
        return (float(whole) if whole else 0.0) + float(num) / float(den)
    return float(token)
# Feet only up to 12: "50 ft in length" is a coiled hose or edging roll, not
# a 50-foot box.
_FEET_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:'(?!')|ft\b|feet\b|foot\b)", re.IGNORECASE)


# Soft goods fold: a 55"-tall hitch-rack dry bag ships in a mailer.
_FOLDS_RE = re.compile(
    r"\b(?:bags?|tents?|tarps?|covers?|banners?|flags?|blankets?|quilts?|"
    r"curtains?|sheets?|throws?|tapestr(?:y|ies))\b", re.IGNORECASE)


def dimensions_line(description: str | None) -> str:
    """The text of the house's "Dimensions:" line, or "" when there is none."""
    # HiBid pads fields with runs of 200+ spaces (and sometimes line breaks);
    # collapsed, the next "-Field:" sits right after the dimensions.
    m = _DIMENSIONS_RE.search(re.sub(r"[ \t]+", " ", description or ""))
    return m.group(1) if m else ""


def dimensions_inches(description: str | None) -> list[float]:
    """Every measurement on the house's "Dimensions:" line, in inches, in the
    order written. Empty when there is no such line or it has no numbers
    ("as shown in the photos")."""
    dims = dimensions_line(description)
    if not dims:
        return []
    sides = [_inches(x) for x in _INCHES_RE.findall(dims)]
    sides += [float(x) * 12 for x in _FEET_RE.findall(dims) if float(x) <= 12]
    return sides


def is_bulky(description: str | None, title: str = "") -> bool:
    """True when the description's dimensions line has a side of 4 ft or more
    and the item isn't something that folds."""
    if _FOLDS_RE.search(title or ""):
        return False
    return any(s >= BULKY_INCHES for s in dimensions_inches(description))


def _logistics_ease(title: str, category: str, description: str) -> str:
    if _PICKUP_ONLY_RE.search(description or ""):
        return "HARD"
    if metal.small_piece_grams(title, description):
        return "EASY"       # its weight in grams is printed: "Lipstick Case" is no cabinet
    if _BULKY_ITEMS_RE.search(title or ""):
        return "HARD"
    hay = f"{title} {category or ''}"
    # Clothing is soft and light — always cheap to ship, so it overrides even
    # the HARD-keyword list (a "leather trench coat" isn't a HARD lot just
    # because a stray word elsewhere in the title matched something).
    if _CLOTHING_RE.search(hay):
        return "EASY"
    if _MAILBOX_RE.search(hay):
        return "EASY"
    # Killers check the TITLE + CATEGORY only. Descriptions carry auctioneer
    # boilerplate ("we sell furniture, vehicles... our moving truck can come
    # to you") that flagged every lot in an auction HARD. The only description
    # signal we trust is the explicit pickup-only phrase above.
    if _SHIP_KILLERS_RE.search(hay) or is_bulky(description, title):
        return "HARD"
    return "NEUTRAL"


# Public name for callers outside the import pipeline (reprice worker):
# reclassify a lot's ship tier from its stored fields.
classify_logistics = _logistics_ease


# HiBid serves time-left as a relative string ("2d  6h  30m", "45m").
# Converted to an absolute timestamp at fetch so the UI can show a LIVE
# countdown instead of a snapshot that goes stale the moment it's stored.
_TIME_LEFT_RE = re.compile(
    r"(?:(\d+)\s*d)?\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?\s*(?:(\d+)\s*s)?",
    re.IGNORECASE)


def _closes_at_from_time_left(s: str | None):
    if not s:
        return None
    m = _TIME_LEFT_RE.match(s.strip())
    if not m:
        return None
    d, h, mi, sec = (int(x) if x else 0 for x in m.groups())
    total = d * 86400 + h * 3600 + mi * 60 + sec
    if total <= 0:
        return None   # "Bidding Closed" and friends parse to zero
    return datetime.now() + timedelta(seconds=total)


_ESTIMATE_NUM_RE = re.compile(r"([\d,]+(?:\.\d+)?)")


def parse_estimate(s) -> tuple:
    """('850.00 - 1,500.00 USD') → (850.0, 1500.0). A single number fills
    both ends; junk or missing text → (None, None)."""
    if not s:
        return (None, None)
    nums = [float(m.replace(",", "")) for m in _ESTIMATE_NUM_RE.findall(str(s))][:2]
    if not nums or nums[0] <= 0:
        return (None, None)
    low = nums[0]
    high = nums[1] if len(nums) > 1 else nums[0]
    if high < low:
        low, high = high, low
    return (low, high)


def _process_lot(raw: dict, auction_ctx: dict) -> dict:
    state = raw.get("lotState") or {}
    pictures = raw.get("pictures") or []
    first_pic = pictures[0] if pictures else {}
    title = raw.get("lead") or ""
    description = raw.get("description") or ""
    category = _lot_category(raw.get("category")) or ""

    current_bid = float(state.get("highBid") or 0.0)
    next_bid = round(float(state.get("minBid") or 0.0), 2)
    premium_mult = auction_ctx.get("premium_mult") or (1 + config.DEFAULT_BUYER_PREMIUM_PCT / 100)
    # effective bid = max(highBid, minBid): zero-bid lots carry cost in minBid
    est_cost = round(max(current_bid, next_bid) * premium_mult, 2)

    if raw.get("shippingOffered") is True:
        source = "Ship"
    elif raw.get("shippingOffered") is False:
        source = "Local Pickup"
    elif _PICKUP_ONLY_RE.search(description):
        source = "Local Pickup"
    else:
        source = auction_ctx.get("source", "Local Pickup")

    est_low, est_high = parse_estimate(raw.get("estimate"))
    return {
        "lot_id": str(raw.get("id")),
        # The auction house's catalog number ("Lot 214") — what you'd punch
        # into HiBid or say to a clerk, unlike lot_id (HiBid's global id).
        "lot_number": str(raw.get("lotNumber") or "").strip() or None,
        # The house's own estimate range ("850.00 - 1,500.00 USD"). Marketing,
        # not market data — but a house rarely lowballs its own consignment,
        # so the LOW end works as a ceiling on weak-evidence resale values.
        "estimate_low": est_low,
        "estimate_high": est_high,
        "title": title,
        "category": category or None,
        "description": description or None,
        "current_bid": current_bid,
        "next_bid": next_bid,
        "bid_count": state.get("bidCount") or 0,
        "est_cost": est_cost,
        "status": state.get("status"),
        "time_left": state.get("timeLeft"),
        "closes_at": _closes_at_from_time_left(state.get("timeLeft")),
        "source": source,
        "logistics_ease": _logistics_ease(title, category, description),
        "lot_link": f"https://hibid.com/lot/{raw.get('id')}",
        "thumbnail_url": first_pic.get("thumbnailLocation"),
        "hd_thumbnail_url": first_pic.get("hdThumbnailLocation"),
        "fullsize_url": first_pic.get("fullSizeLocation"),
        "image_count": len(pictures),
        # Every photo, largest rendition, in listing order. Kept because the
        # first one is often a stock or catalogue shot; the deliberate AI
        # look reads several (workers/enrich.lot_image_urls).
        "image_urls": [u for u in
                       ((pic or {}).get("fullSizeLocation")
                        or (pic or {}).get("hdThumbnailLocation")
                        or (pic or {}).get("thumbnailLocation")
                        for pic in pictures[:MAX_LOT_IMAGES]) if u],
        # nationwide auction + pickup-only lot = unbuyable, never grade as a bargain
        "unreachable_pickup": (auction_ctx.get("source") == "Ship"
                               and source == "Local Pickup"),
    }


async def _assert_event_exists(client: httpx.AsyncClient, hibid_auction_id: int) -> None:
    """Raise HibidEventNotFound unless auctionMap knows the event id. A
    transient failure raises RuntimeError instead (via _graphql's retries) —
    aborting the fetch is always safer than risking the global-feed junk.
    fetch_auction_meta can't serve as this gate: it degrades to {} on
    transient failures, which is indistinguishable from "no such event"."""
    data = await _graphql(client, "EventExists", EVENT_EXISTS_QUERY,
                          {"eventIds": [hibid_auction_id]})
    markers = (data.get("auctionMap") or {}).get("mapMarkers") or []
    ids = {(m.get("auction") or {}).get("id") for m in markers}
    if hibid_auction_id not in ids:
        raise HibidEventNotFound(
            f"HiBid has no auction with event id {hibid_auction_id} — "
            f"nothing was imported. The auction may have ended and been "
            f"removed from HiBid; re-scan to refresh the auction list.")


async def fetch_lots(hibid_auction_id: int, auction_ctx: dict | None = None,
                     search_text: str = "", category_id: int = -1,
                     on_progress=None, should_cancel=None) -> list[dict]:
    """All open lots for one auction, optionally filtered to one HiBid
    category server-side. Paginates at the server-fixed 100/page.

    Raises HibidEventNotFound if the event id doesn't exist on HiBid — see
    _assert_event_exists for why fetching anyway would be destructive.

    on_progress(fetched, total) is called after each page so callers can
    report live counts to the UI."""
    ctx = auction_ctx or {}
    lots: list[dict] = []
    async with httpx.AsyncClient() as client:
        await _assert_event_exists(client, hibid_auction_id)
        page = 1
        total = None
        while page <= MAX_LOT_PAGES:
            if should_cancel and should_cancel():
                break
            data = await _graphql(client, "LotSearch", LOT_SEARCH_QUERY, {
                "auctionId": hibid_auction_id, "pageNumber": page,
                "searchText": search_text, "category": category_id,
            })
            paged = (data.get("lotSearch") or {}).get("pagedResults") or {}
            batch = paged.get("results") or []
            if total is None:
                total = paged.get("totalCount") or 0
            if not batch:
                break
            lots.extend(_process_lot(r, ctx) for r in batch)
            if on_progress:
                on_progress(len(lots), total)
            if len(lots) >= total:
                break
            page += 1
    # closed-lot filtering happens post-fetch
    return [l for l in lots
            if l["status"] != "CLOSED" and l["time_left"] != "Bidding Closed"]


def _same_lot_number(a, b) -> bool:
    """Lot numbers are strings with letters in them ("1a", "162w"), so
    compare them as trimmed, case-folded text rather than as numbers."""
    return str(a or "").strip().lower() == str(b or "").strip().lower()


async def fetch_lots_by_number(hibid_auction_id: int, lot_numbers: list,
                               auction_ctx: dict | None = None,
                               should_cancel=None) -> tuple[list[dict], list]:
    """Just these lots, found by lot number, instead of paging the catalogue.

    lotSearch has no by-id lookup, but its searchText filter is selective
    enough to stand in for one: on a 385-lot sale, searching "1" returned 4
    results, "250" returned 2, and the exact lot was on the first page every
    time. So a handful of lots costs a handful of small requests instead of
    reading the whole catalogue to reach them.

    Returns (lots, missing_numbers). CLOSED lots are NOT filtered out here,
    unlike fetch_lots: a caller refreshing a specific lot needs to be told it
    closed, and silence would read as "not found". Anything genuinely not
    found is returned in `missing` so the caller can decide - absence is not
    evidence of closure when the search itself might simply have missed.
    """
    ctx = auction_ctx or {}
    found: list[dict] = []
    missing: list = []
    seen: set = set()
    async with httpx.AsyncClient() as client:
        await _assert_event_exists(client, hibid_auction_id)
        for number in lot_numbers:
            if should_cancel and should_cancel():
                break
            if number is None or str(number).strip() == "":
                missing.append(number)      # nothing to search on
                continue
            data = await _graphql(client, "LotSearch", LOT_SEARCH_QUERY, {
                "auctionId": hibid_auction_id, "pageNumber": 1,
                "searchText": str(number), "category": -1,
            })
            paged = (data.get("lotSearch") or {}).get("pagedResults") or {}
            hit = None
            for raw in (paged.get("results") or []):
                lot = _process_lot(raw, ctx)
                if _same_lot_number(lot["lot_number"], number):
                    hit = lot
                    break
            if hit is None:
                missing.append(number)
            elif hit["lot_id"] not in seen:
                seen.add(hit["lot_id"])
                found.append(hit)
    return found, missing


async def download_image(url: str) -> Optional[bytes]:
    """Pull a thumbnail from HiBid's CDN — Referer header is mandatory."""
    if not url:
        return None
    try:
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
            r = await client.get(url, headers={
                "Referer": "https://hibid.com/",
                "User-Agent": config.HIBID_USER_AGENT,
            })
        if r.status_code == 200 and len(r.content) > 1000:
            return r.content
    except Exception:
        pass
    return None


COUNT_QUERY = """
query LotCount($auctionId: Int!, $category: CategoryId, $searchText: String) {
  lotSearch(input: {auctionId: $auctionId, searchText: $searchText, category: $category}, pageNumber: 1) {
    pagedResults { totalCount }
  }
}
"""


async def count_matching_lots(hibid_ids: list[int], category_id: int,
                              search_text: str = "") -> dict[int, int]:
    """How many lots in each auction match a HiBid category and/or a
    keyword — one cheap call per auction, batched concurrently. The two
    filters compose (HiBid ANDs them server-side, same as fetch_lots).
    Failures just omit the auction."""
    out: dict[int, int] = {}

    async def one(client: httpx.AsyncClient, aid: int) -> None:
        try:
            data = await _graphql(client, "LotCount", COUNT_QUERY,
                                  {"auctionId": aid, "category": category_id,
                                   "searchText": search_text})
            out[aid] = ((data.get("lotSearch") or {}).get("pagedResults") or {}).get("totalCount", 0)
        except Exception as exc:
            logger.warning("lot count failed for auction %s: %s", aid, exc)

    async with httpx.AsyncClient() as client:
        for i in range(0, len(hibid_ids), AUCTION_BATCH):
            batch = hibid_ids[i:i + AUCTION_BATCH]
            await asyncio.gather(*(one(client, aid) for aid in batch))
    return out
