"""Gold and silver content, read from a lot's own words, and what it melts for.

Jewelry houses print the karat in the title ("14K Yellow Gold ...") and the
weight in the description ("total grams are 4.42"). Together with the day's
spot price that is a floor no comp search can argue with: the AI audit once
valued a 5.08g 14K bracelet at $45, under half its gold.

Deliberately conservative, because it becomes a price floor:
- gold-filled, plated, vermeil, gold-tone and "gold over" pieces carry no
  gold worth counting, and gold over sterling is priced as sterling;
- a piece naming both ("Sterling & 14K") is priced as the cheaper metal;
- a weight that includes stones or pearls counts only STONE_METAL_SHARE of
  it as metal.

Spot prices come from gold-api.com (free, no key), fetched at most every
SPOT_TTL and kept in the settings table so a failed fetch falls back to the
last good one. With no price at all there is no floor - never a guess.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone

import httpx

logger = logging.getLogger(__name__)

TROY_OZ_GRAMS = 31.1035
STONE_METAL_SHARE = 0.7
SPOT_TTL = 6 * 3600
SPOT_URL = "https://api.gold-api.com/price/{symbol}"
_SETTINGS_KEY = "spot_prices"

_NOT_SOLID_RE = re.compile(
    r"\b(gold[\s-]*filled|g\.?f\.?|gold[\s-]*plated|plated|vermeil|gold[\s-]*tone|"
    r"goldtone|rolled[\s-]*gold|r\.?g\.?p\.?|h\.?g\.?e\.?|electroplated?|gold[\s-]*over|"
    r"gold[\s-]*wash(?:ed)?|gold[\s-]*dipped|gold[\s-]*pl|gold[\s-]*ip|r\.?g[\s-]*pl)\b", re.IGNORECASE)
# "Native American Non Sterling Squash Necklace" read as Sterling and was
# priced by $1,300 silver ones (2026-12-29). Not "Forget Me Not Sterling
# Bracelet", which is silver, nor "not marked sterling", which may be.
_OF = r"(?:(?:real|solid|genuine|actual|pure)\s+)?"
NOT_SILVER_RE = re.compile(
    rf"(?<!me )(?<!me-)\b(?:non|not|isn'?t|aren'?t|no)[\s-]+{_OF}"
    r"(?:sterling(?:\s+silver)?|(?:925\s+)?silver|\.?925)\b", re.IGNORECASE)
NOT_GOLD_RE = re.compile(
    rf"\b(?:non|not|isn'?t|aren'?t|no)[\s-]+{_OF}gold\b", re.IGNORECASE)
_KARAT_RE = re.compile(r"\b(8|9|10|12|14|18|20|21|22|24)\s*(?:k|kt|karat)\b", re.IGNORECASE)
_SILVER = [
    (re.compile(r"\b(?:999|\.999)\s*(?:fine\s*)?silver\b|\bfine\s+silver\b", re.I), 0.999),
    # "Sterlign" too: one house misspells it on 6 lots in 118, and those read
    # as no metal at all (Special Christmas Jewelry, 2026-12-28).
    (re.compile(r"\bsterl(?:ing|ign|in|lng)\b|\b\.?925\b|\bs925\b", re.I), 0.925),
    (re.compile(r"\b\.?950\s+(?:\w+\s+)?silver\b", re.I), 0.950),
    (re.compile(r"\bcoin\s+silver\b|\b\.?900\s+silver\b", re.I), 0.900),
    (re.compile(r"\b\.?800\s+silver\b", re.I), 0.800),
]
# ".8g" is under a gram: read as 8, it put $531 of gold in a $126 charm
# (HiBid 805930, 2026-12-29). After a word, "wide.8g" could be either: skipped.
_LONE_NUM = r"((?<!\w)(?<!\d\.)\.\d+|(?<!\d)\d+\.\d+|(?<![\w.])\d+)"
_NUM = r"(\d+(?:\.\d+)?|\.\d+)"
_GRAMS_RES = [
    # "4.42 grams", "15.7g"
    # "26.04 total grams", "12+ total grams" - which else read the ring size.
    re.compile(_LONE_NUM + r"(?:\+?\s*total\s+|\s*)(?:g|gr|grams?|gms?)\b", re.IGNORECASE),
    # "total grams23.25"
    re.compile(r"\bgrams?" + _NUM, re.IGNORECASE),
    # "total grams are 4.42", "total grams including 925 are 30.90",
    # "Grams: 2.7" - the number the sentence says the grams ARE.
    re.compile(r"\bgrams?\b[^.\d]{0,40}?(?:\d+\s+)?(?:are|is|=|:|of)\s*" + _NUM,
               re.IGNORECASE),
    # "total grams with stone 5.89" - the first number after "grams".
    re.compile(r"\bgrams?\b[^\d]{0,25}?" + _NUM, re.IGNORECASE),
]
# Purity stamps, not weights: "total grams including 925 are 30.90" read as
# 925 grams of sterling and a $479 max bid on a 31 g bracelet (2026-11-30).
_HALLMARKS = {375, 417, 585, 750, 800, 900, 916, 925, 950, 958, 999}
# "Size: 7 Gram Weight: 2.65" is a size 7 ring, not 7 grams: that put $233 of
# gold in a ring holding $62 (HiBid 805717 lot 53, 2026-12-29).
_NEXT_IS_THE_WEIGHT_RE = re.compile(r"\s*(?:weight|wt)\b\.?\s*[:=-]?\s*\.?\d", re.IGNORECASE)
_SIZE_BEFORE_RE = re.compile(r"\bsize\s*(?:is|:|-)?\s*$", re.IGNORECASE)
# "TR582-131GR" is a style number (lot 85, same sale). "14K-3.2g" is a weight.
_CODE_BEFORE_RE = re.compile(r"(?<![\w-])(?=[\w-]*[a-z])(?=[\w-]*\d)([\w-]+)-$", re.IGNORECASE)
_STAMP_RE = re.compile(r"(?:\d{1,2}k[a-z]{0,2}|s?925)$", re.IGNORECASE)
_DWT_RE = re.compile(_LONE_NUM + r"\s*dwt\b", re.IGNORECASE)
_STONE_RE = re.compile(
    r"\b(with\s+stones?|diamonds?|pearls?|jade|emeralds?|rub(?:y|ies)|sapphires?|opals?|"
    r"turquoise|garnets?|amethysts?|topaz|onyx|coral|cameo|tiger'?s?\s*eye|crystals?|"
    r"stones?|gem(?:stone)?s?|lapis|larimar|sodalite|agate|jasper|amber|malachite|moonstone|quartz|tourmalines?|"
    r"citrines?|peridots?|aquamarines?|tanzanites?|spinels?|morganites?|iolites?|"
    r"carnelian|rhodonite|chrysoprase|labradorite|obsidian|shell|mother\s+of\s+pearl)\b",
    re.IGNORECASE)
# Only part of the piece is the metal: "closure and spacer beads are 14K".
# The weight is then mostly something else - a 30 g smoky topaz necklace
# with a 14K clasp read as 21 g of gold and a $581 max (2026-11-30).
_ACCENT_RE = re.compile(
    r"\b(?:clasp|closure|spacers?|spacer\s+beads?|findings|accents?|end\s+caps?|bail)\b"
    r"[^.]{0,40}?\b(?:are|is)\s+(?:solid\s+)?(?:\d{1,2}\s*k|sterling|gold|silver)\b",
    re.IGNORECASE)
# Strung beads of stone: the share of metal is unknown and usually small.
_BEADED_RE = re.compile(r"\bbead(?:ed|s)?\b", re.IGNORECASE)
# A necklace named for a heavy stone is mostly that stone: a 37.8 g "14K
# Artisan Quartz Necklace" read as all gold and a $1,049 max (2026-11-30).
# Not bracelets: a Navajo lapis cuff is mostly silver, and a stone-bead
# bracelet is caught as beaded. Diamonds and CZ are light, so not listed.
_HEAVY_STONE_RE = re.compile(
    r"\b(quartz|topaz|jasper|lapis|turquoise|amethysts?|jade|coral|pearls?|opals?|onyx|"
    r"agate|malachite|amber|citrine|garnets?|tourmalines?|aquamarine|peridot|carnelian|"
    r"rhodonite|labradorite|shell)\b", re.IGNORECASE)
# A carved jade or a pearl hanging from a gold mount: the stone is most of the
# weight. A 1.67 g jade pendant read as $101 of 18K when the gold is a bail.
_STONE_DROP_RE = re.compile(
    r"\b(?:(jade|pearls?|coral|cameo|amber)\b|amber(?=pendant|necklace|earring|bracelet|ring))",
    re.IGNORECASE)
_DROP_RE = re.compile(r"(?:\b|(?<=amber))(pendant|earrings?|charm)\b", re.IGNORECASE)
# A carat is a fifth of a gram: 95 ct of tanzanite is 19 of a necklace's 21 g,
# which read as $699 of gold. Not "18ct gold", a karat, nor the 8 of "1/8ct".
GRAMS_PER_CARAT = 0.2
_CARATS_RE = re.compile(
    r"(?<![\d/.])(\d+(?:\.\d+)?|\.\d+)\s*-?(?:ct\.?\s*t?w|tcw|ctw|cts?|carats?)\b"
    r"(?!\.?\s*(?:\w+\s+)?gold)", re.IGNORECASE)
_STRAND_RE = re.compile(r"\b(necklace|strand|choker|lariat)\b", re.IGNORECASE)
# Pearls are strung, on a bracelet as on a necklace: 25.7 g of baroque pearls
# with a 14K clasp read as $1,195 of gold. Named by the kind of pearl, that is:
# a "Garnet & Pearl Bracelet" is gold links. A cuff or bangle is metal too.
_PEARL_RE = re.compile(
    r"\b(?:akoya|baroque|freshwater|cultured|tahitian|south\s+sea|strand)\b.*\bpearls?\b|"
    r"\bpearls?\s+strand\b", re.IGNORECASE)
_METAL_BRACELET_RE = re.compile(r"\b(?:cuff|bangle)s?\b", re.IGNORECASE)
_STRUNG_RE = re.compile(r"\b(?:hand[\s-]*)?(?:knotted|strung)\b", re.IGNORECASE)
# A watch weighs its movement and crystal too; the case and band are the
# metal. A 61 g 14K watch read as 61 g of gold (2026-11-30).
WATCH_METAL_SHARE = 0.8
_WATCH_RE = re.compile(r"\bwatch\b", re.IGNORECASE)


def _grams(text: str) -> float | None:
    if re.search(r"\bgauge\b", text, re.IGNORECASE):
        return None
    m = _DWT_RE.search(text)
    if m:
        return round(float(m.group(1)) * 1.5552, 2)
    for rx in _GRAMS_RES:
        for m in rx.finditer(text):
            raw = m.group(1)
            g = float(raw)
            stamp = raw.lstrip(".")         # "925" and ".925" alike
            if "." not in stamp and int(stamp) in _HALLMARKS:
                continue                # a purity stamp, not a weight
            if rx is _GRAMS_RES[0]:
                before = text[max(0, m.start() - 40):m.start()]
                code = _CODE_BEFORE_RE.search(before)
                if (_SIZE_BEFORE_RE.search(before)
                        or _NEXT_IS_THE_WEIGHT_RE.match(text, m.end())
                        or (code and not _STAMP_RE.search(code.group(1)))):
                    continue
            if 0 < g < 5000:
                return g
    return None


def _metal_share(title: str, text: str) -> float | None:
    """How much of the stated weight is the metal, or None when it can't be
    told well enough to put a floor under the price."""
    if _ACCENT_RE.search(text):
        return None                     # only the clasp/spacers are the metal
    stones = bool(_STONE_RE.search(text))
    if stones and _BEADED_RE.search(title):
        return None                     # strung stone beads: mostly stone
    if _HEAVY_STONE_RE.search(title) and _STRAND_RE.search(title):
        return None                     # a stone necklace with metal parts
    if (_PEARL_RE.search(title) and re.search(r"\bbracelet\b", title, re.IGNORECASE)
            and not _METAL_BRACELET_RE.search(title)):
        return None                     # strung pearls and a clasp
    if stones and _STRUNG_RE.search(text):
        return None                     # knotted between the stones
    if _STONE_DROP_RE.search(title) and _DROP_RE.search(title):
        return None                     # a stone or pearl with a small mount
    share = STONE_METAL_SHARE if stones else 1.0
    if _WATCH_RE.search(title):
        share = min(share, WATCH_METAL_SHARE)
    return share


def assess(title: str | None, description: str | None) -> dict | None:
    """The precious metal in a lot, from its title and description, or None.

    Returns {metal, purity, label, grams, metal_grams} - grams as stated,
    metal_grams after the stone allowance. grams may be None when the lot
    names a metal but no weight (the label still helps; there is no melt).
    """
    title = title or ""
    text = f"{title} {description or ''}"
    not_solid = bool(_NOT_SOLID_RE.search(text) or NOT_GOLD_RE.search(text))
    says = NOT_SILVER_RE.sub(" ", text)
    # The title's word is final; a description's only cancels itself.
    silver = (None if NOT_SILVER_RE.search(title)
              else next((p for rx, p in _SILVER if rx.search(says)), None))
    karat = None
    if not not_solid:
        m = _KARAT_RE.search(title) or _KARAT_RE.search(text)
        karat = int(m.group(1)) if m else None
    if karat and silver:
        metal, purity, label = "silver", silver, "Sterling" if silver == 0.925 else f"{silver:.3f} silver"
    elif karat:
        metal, purity, label = "gold", karat / 24, f"{karat}K"
    elif silver:
        metal, purity, label = "silver", silver, "Sterling" if silver == 0.925 else f"{silver:.3f} silver"
    else:
        return None
    grams = _grams(text)
    in_title, in_desc = _grams(title), _grams(description or "")
    if (in_title and in_desc and not _KARAT_RE.search(title)
            and not any(rx.search(title) for rx, _ in _SILVER)
            and max(in_title, in_desc) > 1.5 * min(in_title, in_desc)):
        # The description is of something else: a 10.4 g amber pendant over
        # the text for a 1.7 g gold ring read as 10.4 g of gold.
        return None
    metal_grams = None
    share = _metal_share(title, text)
    if grams and share:
        stones = GRAMS_PER_CARAT * max((float(c) for c in _CARATS_RE.findall(text)), default=0.0)
        if stones < grams:
            metal_grams = round(min(grams * share, grams - stones), 2)
    return {"metal": metal, "purity": purity, "label": label,
            "grams": grams, "metal_grams": metal_grams}


# Heavier than this and "grams" may be a flatware chest or a bar.
SMALL_PIECE_GRAMS = 500


def small_piece_grams(title: str | None, description: str | None) -> float | None:
    """The stated weight of a small precious-metal piece, or None. A listing
    that says "grams are 5.25" settles how big a thimble is: guessed from its
    name it was 5 lb and too big for the mailer, and a lipstick case was
    furniture, so neither could ever be a gold mine."""
    mi = assess(title, description)
    g = mi["grams"] if mi else None
    return g if g and g <= SMALL_PIECE_GRAMS else None


# --- spot prices ------------------------------------------------------------

_spot: dict | None = None
_spot_at = 0.0
_spot_lock = threading.Lock()


def _fetch_spot() -> dict | None:
    try:
        out = {}
        with httpx.Client(timeout=5.0) as c:
            for sym, key in (("XAU", "gold"), ("XAG", "silver")):
                r = c.get(SPOT_URL.format(symbol=sym))
                r.raise_for_status()
                price = float(r.json()["price"])
                if price <= 0:
                    return None
                out[key] = price
        out["at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        return out
    except Exception as exc:  # noqa: BLE001 - a missing floor beats a failed grade
        logger.warning("Spot price fetch failed: %s", exc)
        return None


def spot() -> dict | None:
    """{gold, silver} in USD per troy ounce, plus when they were read."""
    global _spot, _spot_at
    if _spot and time.monotonic() - _spot_at < SPOT_TTL:
        return _spot
    with _spot_lock:
        if _spot and time.monotonic() - _spot_at < SPOT_TTL:
            return _spot
        from . import settings
        fresh = None if os.environ.get("SPOT_OFFLINE") else _fetch_spot()
        if fresh:
            try:
                settings.set(_SETTINGS_KEY, json.dumps(fresh))
            except Exception:  # noqa: BLE001
                pass
        else:
            try:
                saved = settings.get(_SETTINGS_KEY)
                fresh = json.loads(saved) if saved else None
            except Exception:  # noqa: BLE001
                fresh = None
        _spot, _spot_at = fresh, time.monotonic()
        return _spot


def melt_value(info: dict | None, prices: dict | None = None) -> float | None:
    """What the metal in a lot is worth at spot, or None without weight or price."""
    if not info or not info.get("metal_grams"):
        return None
    prices = prices if prices is not None else spot()
    if not prices or not prices.get(info["metal"]):
        return None
    per_gram = prices[info["metal"]] / TROY_OZ_GRAMS
    return round(info["metal_grams"] * info["purity"] * per_gram, 2)
