"""Gram weights the melt floor can trust. Pure.

The estate jewelry auction (2026-11-30) showed max bids of $479-$1,709 on
pieces the audit valued at $180-$350, every one from a bad weight.
"""

import pytest

from app.services import metal


@pytest.mark.parametrize("title,desc,metal_grams", [
    # A purity stamp is not a weight.
    ("Fine 18K & Sterling Silver Designer Bracelet",
     "measures 7\", total grams including 925 are 30.90", 30.9),
    # Only the clasp and spacers are gold: no floor.
    ("FINE 14K Yellow Gold Smoky Topaz Necklace",
     "Signed and tested, closure and spacer beads are 14K, measures 14\", total grams of this piece are 30.08",
     None),
    # A necklace named for a heavy stone is mostly stone: no floor.
    ("14K Yellow Gold Fine Artisan Quartz Necklace",
     "So fine, signed and tested, total grams for the whole piece are 37.76", None),
    ("14K Yellow Gold Fine Jasper Beaded Necklace", "total grams are 22.4", None),
    # A watch is part movement.
    ("14K Yellow Gold Fine Andre Cheval Watch - 60+ GRAM",
     "band is solid 14K, watch backing is 14K, TOTAL Grams of the entire watch are 61.29", 49.03),
    # Unchanged: plain gold, a stone ring, a diamond bracelet.
    ("Fine 14K Yellow Gold Twisted Chain Necklace", "total grams are 3.85", 3.85),
    ("14K Yellow Gold Fine White Tourmaline Ring", "size is 5.75, total grams are 2.13", 1.49),
    ("14K White Gold Diamond Tennis Bracelet", "total grams are 10.2", 7.14),
    ("Navajo Sterling Lapis Cuff Bracelet", "Total grams: 38.0", 26.6),
])
def test_metal_grams(title, desc, metal_grams):
    assert metal.assess(title, desc)["metal_grams"] == metal_grams


@pytest.mark.parametrize("desc,grams", [
    ("total grams including 925 are 30.90", 30.9),
    ("total grams are 4.42", 4.42),
    ("Grams: 2.7", 2.7),
    ("weighs 15.7g", 15.7),
    ("total grams with stone 5.89", 5.89),
    ("stamped 925, no weight given", None),
])
def test_grams(desc, grams):
    assert metal._grams(desc) == grams
