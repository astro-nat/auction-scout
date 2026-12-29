"""Is this lot a luxury watch? One of the gold-mine switches.

Six Rolexes were gold mines at $6 to $30 bids with a day to go (HiBid
805717, 2026-12-29). They close in the thousands, two thirds of them have
aftermarket parts, and the "hide bids over $500" filter only sees the bid
so far. The user doesn't bid on luxury, so by default they aren't gold.

The watch itself only. Boxes, links, manuals and straps are on the BOLO list
("Rolex accessories") and stay in. So do everyday makers: Seiko, Citizen,
Bulova, Hamilton, Longines.
"""

from __future__ import annotations

import re

# Names that are only ever a watch.
_WATCHMAKER_RE = re.compile(
    r"\b(?:rolex|patek(?:\s+philippe)?|audemars(?:\s+piguet)?|vacheron(?:\s+constantin)?|"
    r"breitling|panerai|hublot|jaeger[\s-]*lecoultre|blancpain|girard[\s-]*perregaux|"
    r"ulysse\s+nardin|franck\s+muller|richard\s+mille|tag\s+heuer|grand\s+seiko|"
    r"a\.?\s*lange(?:\s*&\s*s[oö]hne)?)\b", re.IGNORECASE)
# Names on other things too: Cartier rings, Omega cameras, Tudor furniture.
_ALSO_MAKES_RE = re.compile(
    r"\b(?:omega|cartier|tudor|iwc|zenith|breguet|chopard|piaget|bvlgari|bulgari|corum|"
    r"heuer|chanel|hermes|herm[eè]s|harry\s+winston)\b", re.IGNORECASE)
_WATCH_RE = re.compile(r"\b(?:wrist\s*)?watch(?:es)?\b|\bchronograph\b|\bchronometer\b", re.IGNORECASE)
_MODEL_RE = re.compile(
    r"\b(?:seamaster|speedmaster|de\s+ville|constellation|black\s+bay|submariner|datejust|"
    r"day[\s-]*date|daytona|gmt[\s-]*master|yacht[\s-]*master|oyster\s+perpetual|"
    r"sea[\s-]*dweller|santos|pilot'?s|portugieser|el\s+primero)\b", re.IGNORECASE)
# "with box and papers" is the watch, with its box.
_WITH_RE = re.compile(
    r"(?:\bw/\s*|\b(?:with|in)\b\s*|&\s*|\+\s*|\band\b\s*|,\s*)(?:\w+\s+){0,2}"
    r"(?:box(?:es)?|papers?|cards?|pouch|links?|manuals?|booklets?|case|straps?|bands?)\b"
    r"(?:\s*(?:&|and|/|\+)\s*(?:papers?|cards?|box|manuals?|booklets?))*|"
    r"\bbox\s*(?:&|and|/)\s*papers?\b", re.IGNORECASE)
# Words a whole watch's title also uses need a second look: "Link" is a Tag
# Heuer model, "manual" is how it winds, "gold cap" is how it's plated.
_NOT_THE_WATCH_RE = re.compile(
    r"\b(?:box(?:es)?|links|booklets?|brochures?|catalog(?:ue)?s?|pouch|papers|"
    r"hang\s*tags?|winders?|stands?|posters?|(?:patent|wall|canvas)\s+art|prints?|signs?|"
    r"clocks?|key\s*chains?|parts?|inserts?|tools?|ads?|advert\w*|books?|magazines?|pens?|"
    r"hats?|baseball\s+caps?|style|homage|replica|inspired|holder|wallet|t?-?shirts?|"
    r"umbrella|spoons?|manuals)\b|"
    r"\b(?:straps?|crystals?)\b(?!.*\bwatch)|"
    r"\b(?:instruction|owner'?s|service)\s+manual\b|"
    r"\b(?:for|fits)\s+(?:a\s+)?(?:rolex|omega|cartier|tudor|breitling)\b|"
    r"\b(?:band|bracelet|dial|bezel|crown|hands|movement|case)\s+only\b|"
    r"\b(?:bands?|bezel|link|manual|display|clasp|buckle)\s*$", re.IGNORECASE)


def is_luxury_watch(title: str | None, category: str | None = None) -> bool:
    title, category = title or "", category or ""
    maker = _WATCHMAKER_RE.search(title)
    if not maker and not _ALSO_MAKES_RE.search(title):
        return False
    if _NOT_THE_WATCH_RE.search(_WITH_RE.sub(" ", title)):
        return False
    return bool(maker or _WATCH_RE.search(title) or _WATCH_RE.search(category)
                or _MODEL_RE.search(title))
