"""The BOLO priorities set from 2026 resale results. Pure.

High is T1, medium T2, low T3. Plain low-priority junk (DVD lots, fidget
toys, moissanite) deliberately has no entry: anything on the list gets
flagged, which is the opposite of deprioritizing it.
"""

import pytest

from app.services.bolo import BoloMatcher

m = BoloMatcher()


def _hit(title):
    r = m.match(title, "") or {}
    return r.get("brand"), r.get("tier")


@pytest.mark.parametrize("title,brand,tier", [
    ("Vintage 1960 USAF CWU-1/P Flight Suit Orange Coveralls", "Military and flight gear", 1),
    ("Nakamichi CR-1A 2 Head Cassette Deck", "Nakamichi and cassette decks", 1),
    ("Chrome Hearts Large Zipper Leather Sunglasses Eyeglass Case", "Chrome Hearts", 1),
    ("Vintage COR COR Ride On Train Coal Tender No 62-22 Pressed Steel", "Pressed-steel antique toys", 1),
    ("Buddy L Dump Truck 1930s", "Pressed-steel antique toys", 1),
    ("Vintage West Germany Bronze Agnus Dei Brutalist Wall Cross", "West German and brutalist decor", 1),
    ("Marilyn Monroe 1998 ANDY WARHOL Block China Blue Plate", "Andy Warhol collectibles", 1),
    ("Chloé Nomade 2.5oz Women's Eau de Parfum", "Designer perfume (new in box)", 1),
    ("Chanel No 5 Perfume 3.4 oz New Sealed", "Designer perfume (new in box)", 1),
    ("Harry Potter Scene it? Complete Cinematic Journey Game", "Board games (sealed or complete)", 1),
    ("Trivial Pursuit Genus III", "Board games (sealed or complete)", 1),
    ("Vintage Rolex Creation Geneve Watch Presentation Box", "Rolex accessories", 1),
    ("Antique 14K Gold Tigers Eye Watch Fob", "Solid gold (10K-24K)", 1),
    ("Marantz 2230 Receiver", "Marantz / Pioneer / Sansui vintage audio parts", 1),
    ("Bosca Nappa Vitello Black Leather Trifold Wallet", "Leather wallets", 2),
    ("Tan Brown Suede Leather Bifold Wallet Mens", "Leather wallets", 2),
    ("Lot of 50 Cassette Tapes 80s Rock", "Cassette tapes", 2),
    ("Vintage Pyrex 24-C Brown Replacement Lid", "Pyrex vintage", 2),
    ("Graphic Tee Mens L", "Graphic tees (modern & unsorted)", 3),
    ("Refrigerator Door Shelf Bin Frigidaire 240338101", "Frigidaire", 3),
    ("Hot Wheels Redline Custom Camaro", "Hot Wheels collector variants", 3),
])
def test_priority_tiers(title, brand, tier):
    assert _hit(title) == (brand, tier)


@pytest.mark.parametrize("title", [
    "Lot of DVDs", "Blu-ray Movie Lot 20",
    "81pc Squidgets Fidget Toy Bulk Box",
    "4 CTW Moissanite Stud Earrings 925",
])
def test_low_priority_junk_is_not_flagged(title):
    assert _hit(title) == (None, None)


@pytest.mark.parametrize("title", [
    "Winter Scene Plate With Birds On It",
    "Pressed Steel Wheel Rims 15in",
    "Flight Simulator Yoke Xbox",
    "Empty Bottle Eau de Parfum Display",
    "Faux Leather Wallet Womens",
    "German West Highland Terrier Figurine",
    "Magnavox VHS Video Cassette Tape Rewinder",
])
def test_look_alikes_are_not_flagged(title):
    assert _hit(title) == (None, None)


def test_brand_wallets_keep_their_brand():
    assert _hit("Coach Leather Wallet")[0] == "Coach vintage"
    assert _hit("Loungefly Disney Wallet")[0] == "Loungefly"
