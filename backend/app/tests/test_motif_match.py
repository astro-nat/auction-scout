"""What a piece depicts is what it sells for, and a decade is not a match.

A "1940s Lampwork Glass Bird ... Necklace" was priced at $40 off eleven 1940s
necklaces, one of which had birds; the user flagged it (2026-12-28). Pure."""

import pytest

from app.services import pricing
from app.services.pricing import _era_match, _motif_match, _relevant, query_variants

BIRD = "1940s Lampwork Glass Bird Lucite Acrylic Bead Necklace 18in"
WRONG = ["Vintage 1940s silver tone multicolor Czech glass heart rhinestones necklace",
         "Vtg 1940s Glass Fruit Salad Necklace Bracelet Earrings Parure Set Tutti Frutti",
         "Vintage 1940s Art Deco Square Amber Glass Stones Silver Tone Necklace 16\""]
MURANO = "Vtg 1940s-50s Murano Venetian Art Glass Red Birds Berries Leaves Necklace 17\""


@pytest.mark.parametrize("comp", WRONG)
def test_a_necklace_without_birds_is_not_a_comp(comp):
    assert not _motif_match(BIRD, comp)


@pytest.mark.parametrize("comp", [MURANO, "Vintage Bluebird Glass Necklace"])
def test_a_bird_is(comp):
    assert _motif_match(BIRD, comp)


def test_the_figure_outranks_the_technique():
    beads = "Vintage Large Multi Color Lampwork Art Blue Glass Blue Lucite Beaded Necklace"
    assert not _motif_match(BIRD, beads)
    assert _motif_match("1940s Lampwork Glass Bead Necklace", beads)
    assert not _motif_match("1940s Lampwork Glass Bead Necklace", "1940s Czech Glass Necklace")


@pytest.mark.parametrize("title,comp,ok", [
    # The modern pieces that priced it at $15.74 once the decade was ignored.
    (BIRD, "Lampwork Iridescent Glass Bird Pendant Necklace With Leaf Charm On Ball Chain", False),
    (BIRD, MURANO, True),
    (BIRD, "Vintage Glass Bird Necklace", True),           # old, no decade given
    (BIRD, "Antique Glass Bird Necklace c. 1935", True),   # near enough
    (BIRD, "50s Glass Bird Necklace", True),
    (BIRD, "Vintage 1980s Glass Bird Necklace", False),    # old, another era
    ("Vintage Sterling Bracelet", "Sterling Bracelet 7in", False),
    ("Vintage Sterling Bracelet", "VTG Sterling Bracelet", True),
    ("Vintage Sterling Bracelet", "1970s Sterling Bracelet", True),
    ("Sterling Bracelet", "Sterling Bracelet 925", True),  # the lot claims no age
    ("Sterling MCM Style Pendant", "Sterling Pendant", True),
    ("Vtg Coleman Model 220J Lantern", "Coleman 220J Lantern", True),  # the model says it
    ("Vintage 14K Gold Ring 22.16g", "14K Gold Ring", False),          # a weight does not
    ("2000s Pokemon Binder", "Pokemon Binder", True),
])
def test_an_old_piece_needs_old_comps(title, comp, ok):
    assert _era_match(title, comp) is ok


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
