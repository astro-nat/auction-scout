"""A comp set must name the item, not just share its words. Pure.

The 2026-11-27 audit: 24 of 1,449 priced lots had comps that passed the
word-count relevance check without one of them naming the item.
"""

import pytest

from app.services import pricing


def _c(*titles):
    return [{"title": t, "price": 50.0, "kind": "sold"} for t in titles]


@pytest.mark.parametrize("title,comps", [
    ("Soft Tissue System Standard Thoracic Pivot 00-4508",
     _c("Dental Diode Laser System Wireless laser Pen soft tissue Perio",
        "RockTape RockBlade Mohawk IASTM Soft Tissue System With Case")),
    ("Max Laate Zuni Antler Bat Fetish Carving 6 inch",
     _c("MacBook Pro 16-inch M3 Max 40-Core GPU 128GB RAM 2TB SSD")),
    ("Vintage Fred Harvey Era Sterling Silver Turquoise Stamped Bar Pin Brooch",
     _c("Vintage Fred Harvey Era Sterling Silver Turquoise Stampwork Ring 7.25",
        "Old Vintage Fred Harvey Era Navajo Turquoise Hand Stamped Sterling Bracelet")),
    ("14PCS Blue Class of 2026 Yard Signs with Stakes fo",
     _c("14pcs Lot 3.74ct t.w Pear Blue Sapphire - Africa Gemstone")),
])
def test_a_set_that_never_names_the_item_is_rejected(title, comps):
    assert not pricing.comps_name_item(title, comps)


@pytest.mark.parametrize("title,comps", [
    ("Vtg Coleman Model 220J Double Mantle Lantern", _c("Coleman 220J lantern green")),
    # A synonym counts: sellers list a brooch as a pin, a cuff as a bracelet.
    ("Navajo Sterling Turquoise Stamped Brooch", _c("Navajo Sterling Turquoise Pin")),
    ("Navajo Sterling Turquoise Cuff", _c("Navajo Sterling Turquoise Bracelet 45g")),
    # A cut-off last word: the words before it still name the item.
    ("Cumbor Extra Wide Baby Gate, 36.6-69\" Walk-Th", _c("Mom's Choice Extra Wide Baby Gate")),
    # Sizes, colors and qualifiers at the end are skipped.
    ("Signed Navajo Sterling Turquoise Ring Sz 9.5", _c("Navajo turquoise ring sterling")),
    ("Nintendo Switch Lite - Blue", _c("Nintendo Switch Lite Turquoise Handheld")),
    # Hyphens don't matter.
    ("2 Pack Shurtape T-Rex Duct Tape", _c("T-Rex Heavy Duty Duct Tape")),
    # One stray comp in a good set is fine.
    ("Coleman Lantern", _c("Coleman 228H Lantern", "Coleman cooler")),
])
def test_a_set_that_names_the_item_is_kept(title, comps):
    assert pricing.comps_name_item(title, comps)


def test_pricing_moves_on_to_a_wording_that_finds_the_item(monkeypatch):
    """The Pivot: the narrow searches find nothing, a broad one finds lasers.
    Rejecting that set leaves the lot unpriced rather than priced as a laser."""
    def lookup(q, count=120):
        if q.lower().startswith("soft tissue") and "thoracic" not in q.lower():
            return [{"price": 156.0, "title": "Dental Diode Laser System soft tissue Pen",
                     "kind": "sold"}] * 8
        return []
    monkeypatch.setattr(pricing, "_soldcomps_lookup", lookup)
    monkeypatch.setattr(pricing, "_active_lookup", lambda q: [])
    result = pricing.lookup_comps("Soft Tissue System Standard Thoracic Pivot")
    assert result["est_resale"] is None
