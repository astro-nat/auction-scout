"""What a piece depicts is what it sells for, and a decade is not a match.

A "1940s Lampwork Glass Bird ... Necklace" was priced at $40 off eleven 1940s
necklaces, one of which had birds; the user flagged it (2026-12-28). Pure."""

import pytest

from app.services import pricing
from app.services.pricing import _motif_match, _relevant, query_variants

BIRD = "1940s Lampwork Glass Bird Lucite Acrylic Bead Necklace 18in"
WRONG = ["Vintage 1940s silver tone multicolor Czech glass heart rhinestones necklace",
         "Vtg 1940s Glass Fruit Salad Necklace Bracelet Earrings Parure Set Tutti Frutti",
         "Vintage 1940s Art Deco Square Amber Glass Stones Silver Tone Necklace 16\""]
MURANO = "Vtg 1940s-50s Murano Venetian Art Glass Red Birds Berries Leaves Necklace 17\""


@pytest.mark.parametrize("comp", WRONG)
def test_a_necklace_without_birds_is_not_a_comp(comp):
    assert not _motif_match(BIRD, comp)


@pytest.mark.parametrize("comp", [MURANO, "Lampwork Glass Bead Necklace Blue",
                                  "Vintage Bluebird Glass Necklace"])
def test_a_bird_or_lampwork_is(comp):
    assert _motif_match(BIRD, comp)


@pytest.mark.parametrize("title,comp,ok", [
    ("Sterling Navajo Lizard Pin", "Vintage Sterling Gecko Brooch", True),
    ("Sterling Navajo Lizard Pin", "Vintage Navajo Sterling Leaf Pin", False),
    ("Monarch Butterflies Brooch", "Enamel Butterfly Pin", True),
    ("Sterling Owl Pin", "Sterling Bird Pin", False),
    ("Rhinestone Brooch", "Rhinestone Butterfly Brooch", True),   # the lot names nothing
    ("Cat 6 Ethernet Cable 50ft", "Cat6 Ethernet Cable 50 ft", True),
    ("Gold Cat's Eye Ring", "14K Chrysoberyl Ring", True),
    ("Birdseye Maple Box", "Maple Box", True),
])
def test_motifs(title, comp, ok):
    assert _motif_match(title, comp) is ok


def test_a_decade_never_counts_as_a_matching_word():
    q = "1940s Lampwork Glass Necklace"
    assert not _relevant(q, "Vintage 1940s Czech Glass Necklace")
    assert _relevant(q, "Lampwork Glass Necklace Blue Venetian")
    # A year is identity on a coin; only the written decade is dropped.
    assert _relevant("1940 Jefferson Nickel", "1940 Nickel BU")


def test_the_short_searches_keep_the_bird_not_the_decade():
    full, *short = query_variants(BIRD)
    assert full.startswith("1940s")
    assert short and all("1940s" not in v for v in short)
    assert "Bird" in short[1]


def test_the_lot_that_was_flagged(monkeypatch):
    comps = [{"title": t, "price": p, "url": "u", "date": "d", "kind": "sold"}
             for t, p in [*((w, 40.0) for w in WRONG), (MURANO, 65.99)]]
    monkeypatch.setattr(pricing, "_soldcomps_lookup", lambda q: [dict(c) for c in comps])
    got = pricing.lookup_comps(BIRD)
    assert [c["title"] for c in got["comps"]] in ([], [MURANO])
