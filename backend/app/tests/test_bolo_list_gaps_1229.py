"""BOLO list gaps and wrong tags found on 2026-12-29. Real titles. Pure."""

import pytest

from app.services.bolo import BoloMatcher

m = BoloMatcher()
SILVER, GOLD, FILLED = "Sterling silver", "Solid gold (10K-24K)", "Gold-filled"
JEWELRY = "James Avery + Brighton + Pandora"
POKEMON = "Pokemon TCG (vintage 1st Edition)"


def _brand(title, description=""):
    return (m.match(title, description) or {}).get("brand")


@pytest.mark.parametrize("title,brand", [
    ("Sterling Frog on Filigree Leaves Pin", SILVER),
    ("Vtg Sterling & MOP Earrings, Screw Back", SILVER),
    ("950 Sterling Filigree Gemstone Ring", SILVER),
    ("Fine Sterlign Silver Jasper MCM Style Pendant", SILVER),
    ("10K Exxonmobil Pin with Rubies", GOLD),
    ("Early 10K Toggle Front Rice Pearl Necklace", GOLD),
    ("1955 Bulova 10K GF Watch", FILLED),
    ("Cross 10K G.F. Pen Set", FILLED),
    ("Brighton Open Heart Pendant & Earrings Set", JEWELRY),
    ("Brighton Kriss Kross Bandit Leather Bracelet", JEWELRY),
    ("Penn Conventional Fishing Reel with Line", "Penn fishing reels"),
    ("Shimano Spinning Reel & Tackle Set", "Shimano fishing reels"),
    ("Ladies Citizen Day Date Watch, Quartz", "Citizen"),
    ("1961 Topps Ed Mathews #120 HOF Milwaukee Braves", "Topps trading cards"),
    ("1958 Topps Herb Score #352 Cleveland Indians", "Topps trading cards"),
    ("Pokémon Trading Card Binder, 384 Cards Total, All", POKEMON),
    ("07 Pokemon Empoleon LV.X Diamond & Pearl Holo", POKEMON),
])
def test_the_gaps_are_closed(title, brand):
    assert _brand(title) == brand


@pytest.mark.parametrize("title", [
    "Hermes 2010 Buckle Patent Art 24x36",
    "Casio G-Shock 1995 Patent Art 24x36",
    "2026 Idaho 1/4 Goldback New Release Gold 24K",
    "Dallas Fort Worth 1/1000 24K Gold Aurum Note",
    "QuietWalk LV 300 Underlayment, 300 sq ft",
    "Power Wheels Jeep Wrangler Ride-On",
    "Pokemon Rare Gold Foil Cards Lot",
    "Lot of 2 Pokemon Mystery Bags Keychains",
    "Pete Rose 1963 Topps REPRINT Rookie Card",
    "1988 TOPPS HOF NOLAN RYAN CARD",
])
def test_the_wrong_tags_are_gone(title):
    assert _brand(title) is None


@pytest.mark.parametrize("title", [
    "Noritake & Sterling China Dinner Plates",
    "Sterling Plated Serving Tray",
    "British Sterling Cologne 5.7 oz",
    "Sterling Marlin Signed Photo",
    "Sterling by Kohler Shower Base",
    "Finisher Pin 10K Run 2019",
    "10K BTU Window Air Conditioner",
    "14K GP Ring Size 7",
    "14k Rg-pl Natural Oval 4.50ct Morganite Necklace",
    "14K over Brass Hoop Earrings",
    "Senior Citizen Watch Your Step Sign",
    "William Penn Film Reel",
])
def test_the_wider_rules_do_not_overreach(title):
    assert _brand(title) not in (SILVER, GOLD, "Citizen", "Penn fishing reels")


@pytest.mark.parametrize("title,brand", [
    ("Coach Black Patent Leather Top Zip Handbag", "Coach vintage"),
    ("Louis Vuitton LV & ME N Necklace", "Louis Vuitton"),
    ("LV Neverfull Tribute II LTD EDT Van Gogh Limited", "Louis Vuitton"),
    ("Vintage Wrangler Denim Jacket", "Wrangler / Lee vintage"),
    ("14k Gold Cross Stations Necklace", GOLD),
])
def test_the_good_ones_still_match(title, brand):
    assert _brand(title) == brand


def test_plain_sterling_is_read_from_the_title_only():
    assert _brand("Wooden Bowl", "Pickup in Sterling Heights. Sterling reputation.") is None


def test_costume_wording_still_blocks_a_bare_sterling():
    assert _brand("Sterling Look Bracelet", "Silver plated.") is None
