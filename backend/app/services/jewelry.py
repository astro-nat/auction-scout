"""What a piece of jewelry is made of, and which sold listings can price it.

A "Round 7.00ct White Sapphire Classic Ring" was a $2,441 gold mine at an $11
bid (HiBid 337146840, 2026-12-29). Its description said silver and "brass
alloy", "believed to be simulated gemstones"; its six comps were 14K diamond
pieces. The description was never held against the comps.

So: read the listing's own words, and let a comp in only when it is made of
something no better. This never says costume jewelry is worthless - signed
costume sells, and is on the BOLO list. It says costume is priced by costume.
"""

from __future__ import annotations

import re

from .metal import NOT_GOLD_RE, NOT_SILVER_RE

_JEWELRY_RE = re.compile(
    r"\b(rings?|necklaces?|bracelets?|bangles?|earrings?|pendants?|brooch(?:es)?|"
    r"chokers?|anklets?|cuffs?|charms?|lockets?|studs?|hoops?|jewel(?:le)?ry|"
    r"eternity\s+band|wedding\s+band|chains?)\b", re.IGNORECASE)
# Things those words are also on. A watch says 14K on the case or not at all.
_NOT_JEWELRY_RE = re.compile(
    r"\b(watch(?:es)?|wristwatch|key\s*(?:chain|ring)s?|chain\s*saw|napkin\s+rings?|"
    r"ring\s+(?:light|binder|doorbell|camera)|curtain\s+rings?|wind\s+chimes?|tow\s+chain|"
    r"snow\s+chains?|cuff\s*links?|stud\s+finder|jewel(?:le)?ry\s+(?:box|case|armoire|stand|"
    r"display|cabinet|chest)|piston\s+rings?|chain\s+hoist)\b", re.IGNORECASE)

# Rhodium goes over silver and white gold; it says nothing about what's under.
# "Not plated" is a promise, not a finish.
_HARMLESS_RE = re.compile(
    r"\brhodium[\s-]*(?:plat\w+|finish\w*|over)\b|"
    r"\bplated\s+with\s+(?:rhodium|ruthenium)\b|"
    r"\b(?:rhodium|platinum)[\s-]*plated\s+(?=\.?925|sterling)|"
    r"\b(?:not|non|never|isn'?t|aren'?t)[\s-]+(?:gold[\s-]*)?(?:plated|filled|brass|costume)\b",
    re.IGNORECASE)
_COATED = (
    r"gold[\s-]*filled|\bg\.?f\b\.?|plated|vermeil|gold[\s-]*tone|goldtone|silver[\s-]*tone|"
    r"silvertone|rolled[\s-]*gold|\br\.?g\.?p\b\.?|\bh?\.?g\.?e\b\.?|electroplated?|"
    r"gold[\s-]*over|gold[\s-]*wash(?:ed)?|gold[\s-]*dipped|gold[\s-]*layered|"
    r"(?:gold|silver)[\s-]*(?:clad|bonded|overlay|pl\b\.?|ip\b)|\br\.?g[\s-]*pl\b\.?")
_COATED_RE = re.compile(rf"(?:{_COATED})(?![a-z])", re.IGNORECASE)
# These make it costume even where the listing also says 925.
_BASE_METAL_RE = re.compile(
    r"\b(brass|base[\s-]*metal|(?:metal|zinc|brass|copper)\s+alloy|pot\s+metal|german\s+silver|"
    r"costume|fashion\s+jewel(?:le)?ry)\b", re.IGNORECASE)
# These do only when no silver is named: Navajo silver has copper accents,
# and sterling is sold as "nickel free".
_OTHER_METAL_RE = re.compile(
    r"\b(pewter|stainless|titanium|tungsten|copper|nickel|alpaca|alloy|rhinestones?|"
    r"lucite|bakelite)\b", re.IGNORECASE)
# Gold is alloyed WITH copper; the listing for a 14K ring may say so.
_KARAT = r"(?:8|9|10|12|14|16|18|20|21|22|24)\s*(?:k|kt|karat)"
_KARAT_RE = re.compile(rf"\b{_KARAT}\b", re.IGNORECASE)
_PLATINUM_RE = re.compile(r"\bplatinum\b|\bplat(?:inum)?\s*9[05]0\b", re.IGNORECASE)
_GOLD_STAMP_RE = re.compile(r"\b(?:585|750|417)\s+(?:\w+\s+)?gold\b|\bsolid\s+gold\b", re.IGNORECASE)
_SILVER_RE = re.compile(
    r"\bsterl(?:ing|ign|in|lng)\b|(?<![\d.])\.?925\b|\bs925\b|\b(?:fine|coin|solid)\s+silver\b|"
    r"\b\.?(?:800|900|950|999)\s+(?:\w+\s+)?silver\b", re.IGNORECASE)

# How sold listings also write gold: "18ct gold", "14KY", "Pt900", or just
# "yellow gold". Missed, they priced sterling rings at $949 (2026-12-29).
_COMP_GOLD_RE = re.compile(
    r"\b(?:8|9|10|13|14|15|18|21|22|24)\s*(?:ct\.?\s+(?:\w+\s+){0,2}gold|k[ywr]g?)\b|"
    r"\bpt\s*-?9[05]0\b", re.IGNORECASE)

# "14K Rose Gold Finish", "14k over silver": karat words on a coated comp.
_COMP_COATED_RE = re.compile(
    rf"(?:{_COATED})(?![a-z])|\b{_KARAT}\s+(?:\w+\s+){{0,2}}(?:finish|over|gp|ep|pl|tone)\b",
    re.IGNORECASE)

_IMITATION_RE = re.compile(
    r"\b(simulated|simulants?|imitation|faux|synthetic|man[\s-]*made|cubic\s+zirconias?|"
    r"cz|cz's|czs|zirconias?|rhinestones?|paste\s+stones?|"
    r"(?:lab|laboratory)[\s-]*(?:created|grown|made)|"
    r"created\s+(?:white\s+)?(?:sapphires?|rub(?:y|ies)|emeralds?|opals?))\b", re.IGNORECASE)
_LAB_DIAMOND_RE = re.compile(
    r"\b(?:lab|laboratory)[\s-]*(?:created|grown|made)\s+(?:\w+\s+){0,2}diamonds?\b", re.IGNORECASE)
_GENUINE_RE = re.compile(r"\b(natural|genuine|earth[\s-]*mined)\b", re.IGNORECASE)
# "natural Sapphire gemstone ... CZ accents": the stone that matters is real.
# Not "lab created genuine Pink Sapphire", which is somebody's sense of humour.
_GENUINE_STONE_RE = re.compile(
    r"(?<!created )(?<!grown )\b(?:natural|genuine)\s+(?:\w+\s+){0,2}"
    r"(?:diamonds?|sapphires?|rub(?:y|ies)|emeralds?|tanzanites?|alexandrites?)\b", re.IGNORECASE)
# A gold colour with no karat: gold when nothing in the listing says otherwise.
_GOLD_COLOUR_RE = re.compile(r"\b(?:yellow|white|rose)\s+gold\b", re.IGNORECASE)
_PRECIOUS_RE = re.compile(
    r"\b(diamonds?|sapphires?|rub(?:y|ies)|emeralds?|tanzanites?|alexandrites?)\b", re.IGNORECASE)
_DIAMOND_CUT_RE = re.compile(r"\bdiamond[\s-]*cut\b", re.IGNORECASE)

# Shown on the lot where the metal would be.
LABELS = {"base": "Costume", "coated": "Plated or filled"}


def assess(title: str | None, listing: str | None = None,
           category: str | None = None) -> dict | None:
    """{metal, imitation, no_silver} for a jewelry lot; None for anything else.

    metal: 'gold' (or platinum), 'silver', 'coated' (plated or filled),
    'base' (brass, alloy, costume) or 'unstated'. When the listing names
    more than one, the cheapest wins unless the title itself says karat: a
    house selling real gold puts it in the title.
    """
    title = title or ""
    if _NOT_JEWELRY_RE.search(title):
        return None
    if not (_JEWELRY_RE.search(title) or _JEWELRY_RE.search(category or "")):
        return None
    def words(s: str) -> str:
        return NOT_GOLD_RE.sub(" ", NOT_SILVER_RE.sub(" ", _HARMLESS_RE.sub(" ", s)))
    head = words(title)
    text = f"{head} {words(listing or '')}"
    denied_silver = bool(NOT_SILVER_RE.search(title))
    denied_gold = bool(NOT_GOLD_RE.search(f"{title} {listing or ''}"))
    karat_title = bool(_KARAT_RE.search(head) or _PLATINUM_RE.search(head)
                       or _GOLD_STAMP_RE.search(head))
    if _COATED_RE.search(head):
        metal = "coated"
    elif karat_title:
        # "10K Gold Ring ... shank is gold filled": the description takes it back.
        metal = "coated" if re.search(
            r"\b(?:shank|band|ring|chain|necklace|bracelet|piece|it|these|they|earrings?)\s+"
            r"(?:is|are)\s+(?:gold[\s-]*filled|(?:gold[\s-]*)?plated)|"
            r"\b(?:made|crafted)\s+(?:with|of|in|from)\s+(?:[\w-]+\s+){0,2}(?:stainless|brass|alloy)\b",
            text, re.IGNORECASE) else "gold"
    elif _BASE_METAL_RE.search(head):
        metal = "base"
    elif _SILVER_RE.search(head):
        metal = "gold" if _KARAT_RE.search(text) and not _COATED_RE.search(text) else "silver"
    elif _BASE_METAL_RE.search(text):
        metal = "base"
    elif _COATED_RE.search(text):
        metal = "coated"
    elif _SILVER_RE.search(text):
        metal = "gold" if _KARAT_RE.search(text) else "silver"
    elif _KARAT_RE.search(text) or _PLATINUM_RE.search(text) or _GOLD_STAMP_RE.search(text):
        metal = "gold"
    elif _OTHER_METAL_RE.search(text):
        metal = "base"
    elif _GOLD_COLOUR_RE.search(text):
        metal = "gold"
    else:
        metal = "unstated"
    if metal == "gold" and denied_gold:
        metal = "coated"
    elif metal in ("silver", "unstated") and denied_silver:
        metal = "base"
    # Costume with no silver in it at all: sterling can't price it either.
    no_silver = metal == "base" and (denied_silver or not _SILVER_RE.search(text))
    stones = _LAB_DIAMOND_RE.sub(" ", text)
    imitation = bool(_IMITATION_RE.search(stones)) and not (
        _GENUINE_RE.search(title) or _GENUINE_STONE_RE.search(text))
    return {"metal": metal, "imitation": imitation, "no_silver": no_silver}


def comp_metal(comp_title: str | None) -> str | None:
    """What a sold listing's title says it is: 'gold', 'coated', or None."""
    t = _HARMLESS_RE.sub(" ", comp_title or "")
    if _COMP_COATED_RE.search(t):
        return "coated"
    if (_KARAT_RE.search(t) or _PLATINUM_RE.search(t) or _GOLD_STAMP_RE.search(t)
            or _COMP_GOLD_RE.search(t)
            or (_GOLD_COLOUR_RE.search(t) and not _SILVER_RE.search(t))):
        return "gold"
    return None


_WORD_RE = re.compile(r"[a-z]{2,}|\d+(?:[./]\d+)?", re.IGNORECASE)
_SMALL_WORDS = {"and", "with", "the", "in", "of", "ct", "ctw", "tcw", "carat", "carats"}


def _same_words(title: str, comp_title: str) -> bool:
    """The comp has every word and number of the lot's title: the same item."""
    mine = {w.lower() for w in _WORD_RE.findall(title)} - _SMALL_WORDS
    return len(mine) >= 4 and mine <= {w.lower() for w in _WORD_RE.findall(comp_title)}


def _finer_setting(info: dict, title: str | None, comp_title: str | None) -> bool:
    """A diamond listing that names no metal, for a silver or plated lot.
    Sellers of silver say so; one that doesn't is nearly always gold, or a
    loose stone."""
    comp = comp_title or ""
    return bool(info["metal"] in ("silver", "coated")
                and _PRECIOUS_RE.search(_DIAMOND_CUT_RE.sub(" ", title or ""))
                and _PRECIOUS_RE.search(_DIAMOND_CUT_RE.sub(" ", comp))
                and not _SILVER_RE.search(comp)
                and comp_metal(comp) != "coated"
                and not _same_words(title or "", comp))


# --- the same kind and size of thing ---------------------------------------
# A 0.9 g, 1 mm chain was priced by 5 mm ropes at $913, and moissanite
# earrings by a Cartier ring (2026-12-29). Each check needs BOTH sides to
# say: silence is never a mismatch.
_TYPES = {
    "ring": re.compile(r"\b(?:rings?|(?:wedding|eternity|anniversary|engagement)\s+bands?)\b", re.I),
    "ears": re.compile(r"\b(?:earrings?|studs?|hoops?|huggies?|ear\s+cuffs?)\b", re.I),
    "wrist": re.compile(r"\b(?:bracelets?|bangles?|(?<!ear )cuffs?|anklets?)\b", re.I),
    "neck": re.compile(r"\b(?:necklaces?|pendants?|chokers?|lockets?|charms?|lavalieres?)\b", re.I),
    "pin": re.compile(r"\b(?:brooch(?:es)?|pins?)\b", re.I),
}
_CHAIN_RE = re.compile(r"\bchains?\b", re.I)
_LOOSE_RE = re.compile(r"\bloose\b", re.I)
_CARAT_RE = re.compile(r"(\d+(?:\.\d+)?|\.\d+)\s*-?(?:ct\.?\s*t?w|tcw|ctw|cts?|carats?)\b(?!\.?\s*(?:\w+\s+)?gold)",
                       re.I)
_FRACTION_RE = re.compile(r"\b(\d+)\s*/\s*(\d+)\s*-?(?:ct|tcw|ctw|carats?)", re.I)
_GRAMS_RE = re.compile(r"(\d+(?:\.\d+)?|\.\d+)\s*(?:g|gr|grs|gms?|grams?)\b", re.I)
_MM_RE = re.compile(r"(\d+(?:\.\d+)?)\s*mm\b", re.I)
MAX_CARAT_RATIO, MAX_GRAM_RATIO, MAX_CHAIN_WIDTH_RATIO = 2.5, 2.0, 1.6


def types(text: str | None) -> set[str]:
    out = {k for k, rx in _TYPES.items() if rx.search(text or "")}
    if not out and _CHAIN_RE.search(text or ""):
        out = {"neck"}
    return out


def _carats(text: str) -> list[float]:
    whole = [int(a) / int(b) for a, b in _FRACTION_RE.findall(text) if int(b)]
    return whole or [float(x) for x in _CARAT_RE.findall(text) if float(x) > 0]


def _near(mine: list[float], theirs: list[float], ratio: float) -> bool:
    if not mine or not theirs:
        return True
    a = max(mine)
    return any(max(a, b) / min(a, b) <= ratio for b in theirs if b > 0)


def same_piece(title: str | None, comp_title: str | None, grams: float | None = None) -> bool:
    """Same type of jewelry, and near enough in carats, weight and, for a
    chain, width."""
    title, comp = title or "", comp_title or ""
    mine, theirs = types(title), types(comp)
    if mine and theirs and not mine & theirs:
        return False
    if mine and not theirs and _LOOSE_RE.search(comp):
        return False
    if not _near(_carats(title), _carats(comp), MAX_CARAT_RATIO):
        return False
    my_grams = [float(grams)] if grams else [float(x) for x in _GRAMS_RE.findall(title) if float(x)]
    if not _near(my_grams, [float(x) for x in _GRAMS_RE.findall(comp)], MAX_GRAM_RATIO):
        return False
    if _CHAIN_RE.search(title) and _CHAIN_RE.search(comp):
        return _near([float(x) for x in _MM_RE.findall(title) if float(x)],
                     [float(x) for x in _MM_RE.findall(comp)], MAX_CHAIN_WIDTH_RATIO)
    return True


def _outclassed(info: dict, comp_title: str | None) -> bool:
    """Plated for a solid gold lot, or diamonds for one with no stones:
    plain 14K hoops were priced by a pair with 2.75 ct (2026-12-29)."""
    if info["metal"] == "gold" and comp_metal(comp_title) == "coated":
        return True
    return bool(info.get("plain") and re.search(
        r"\bdiamonds?\b|\bmoissanite\b", _DIAMOND_CUT_RE.sub(" ", comp_title or ""), re.I))


def wrong_pieces(info: dict | None, title: str, comps: list | None,
                 comp_count: int | None = None) -> str | None:
    """Why the saved comps are the wrong type or size, or None. The saved
    ones are the priciest, so when there were more, only a full miss counts."""
    titles = [c.get("title") for c in (comps or []) if c.get("title")]
    if not info or not titles:
        return None
    bad = sum(1 for t in titles if not same_piece(title, t, info.get("grams"))
              or _outclassed(info, t))
    all_seen = (comp_count or 0) <= len(titles)
    if bad < len(titles) and not (all_seen and bad * 2 > len(titles)):
        return None
    return f"priced from jewelry of a different type, size or weight ({bad} of {len(titles)})"


def comp_fits(info: dict | None, comp_title: str | None, title: str | None = None) -> bool:
    """Can this sold listing price that piece? Turns away solid gold for a
    piece that isn't and real precious stones for simulated ones; given the
    lot's title, also plated for solid gold, and a different type or size."""
    if not info:
        return True
    if title is not None:
        if _outclassed(info, comp_title):
            return False
        if not same_piece(title, comp_title, info.get("grams")):
            return False
        if _finer_setting(info, title, comp_title):
            return False
    if info["metal"] != "gold" and comp_metal(comp_title) == "gold":
        return False
    if info.get("no_silver") and _SILVER_RE.search(NOT_SILVER_RE.sub(" ", comp_title or "")):
        return False
    if info["imitation"]:
        t = _DIAMOND_CUT_RE.sub(" ", comp_title or "")
        if _PRECIOUS_RE.search(t) and not _IMITATION_RE.search(_LAB_DIAMOND_RE.sub(" ", t)):
            return False
    return True


def wrong_comps(info: dict | None, comps: list | None, title: str | None = None,
                comp_count: int | None = None, value: float | None = None) -> str | None:
    """Why the saved comps can't price this piece, or None. For lots priced
    before this rule: a regrade judges them without a new search."""
    if not info or not comps:
        return None
    if title and info["metal"] in ("silver", "coated"):
        kind = "silver" if info["metal"] == "silver" else "plated or gold-filled"
        fits = [c for c in comps if comp_fits(info, c.get("title"))
                  and not _finer_setting(info, title, c.get("title"))]
        # The saved ones are the priciest: with more unsaved, only a full
        # miss counts. With all of them here, two have to be silver.
        all_seen = (comp_count or 0) <= len(comps)
        if len(fits) < (2 if all_seen else 1) and len(fits) < len(comps):
            return (f"{kind}, but priced from gold or unnamed-metal sales "
                    f"({len(comps) - len(fits)} of {len(comps)})")
        # The AI marked a $1,163 gold price down to $225; the two silver
        # sales of that very ring were $48 and $90 (lot 201, 2026-12-29).
        best = max((float(c.get("price") or 0) for c in fits), default=0.0)
        if all_seen and value and best and len(fits) < len(comps) and value > 1.5 * best:
            return f"{kind}, and the comps that match it sold for ${best:.0f} at most"
    bad = [c for c in comps if not comp_fits(info, c.get("title"))]
    if len(bad) * 2 <= len(comps):
        return None
    what = {"base": "costume jewelry", "coated": "plated or gold-filled",
            "silver": "silver", "unstated": "not listed as gold",
            "gold": "simulated stones"}[info["metal"]]
    if info["imitation"] and info["metal"] != "gold":
        what += " with simulated stones"
    return (f"{what}, but priced from solid gold{', silver' if info.get('no_silver') else ''} or real-stone sales "
            f"({len(bad)} of {len(comps)})")
