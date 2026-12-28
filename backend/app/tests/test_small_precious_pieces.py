"""The 118-lot jewelry audit of 2026-12-28: a thimble too big for the mailer,
a lipstick case shipped as furniture, silver the app didn't see. Pure."""

import pytest

from app.services import mailer, metal, pricing, weight
from app.services.hibid import classify_logistics

SIZE = (14.5, 20.0)


@pytest.mark.parametrize("title,desc", [
    ("950 Sterling Filigree Lipstick Case", "solid, grams are 37.56"),
    ("950 Sterling Filigree Thimble", "Grams are 5.04"),
    ("950 Sterling Filigree Paperweight Ball", "Grams are 52.32"),
])
def test_a_stated_gram_weight_settles_the_size(title, desc):
    tier = classify_logistics(title, "", desc)
    lb = weight.estimate(title, tier, metal.small_piece_grams(title, desc))
    assert tier == "EASY" and lb <= 0.3
    assert mailer.fits(title, desc, tier, lb, SIZE)
    assert mailer.wont_be_gold(title, desc, tier, SIZE) is None


def test_pickup_only_still_wins_and_a_real_cabinet_is_still_a_cabinet():
    assert classify_logistics("Sterling Thimble", "", "5 grams, pickup only") == "HARD"
    assert classify_logistics("Oak China Cabinet", "", "holds 500 grams") == "HARD"


@pytest.mark.parametrize("title", ["2pc 950 Sterling Filigree Hair Pins", "Henri Bendel 3pc Stacked Bangles"])
def test_small_jewelry_with_no_weight_fits(title):
    assert mailer.fits(title, "", "NEUTRAL", weight.estimate(title, "NEUTRAL"), SIZE)


@pytest.mark.parametrize("title,tier", [
    ("950 Sterling Filigree Brooch", "EASY"), ("Rhinestone Brooch", "EASY"),
    ("Jasper Pendant", "EASY"), ("Brass Pendant Light", "NEUTRAL")])
def test_jewelry_ships_small(title, tier):
    assert classify_logistics(title, "", "") == tier


@pytest.mark.parametrize("title,desc,label,grams", [
    ("Fine Sterlign Silver Jasper Pendant", "total grams are 22.22", "Sterling", 15.55),
    ("RARE 950 Solid Silver Filigree Boat Figurine", "all 950 silver, grams are 47.42", "0.950 silver", 47.42),
    # Not the ring size, and "gemstone" is a stone.
    ("RARE 950 Sterling Rutilated Quartz Ring", "So fine, 12+ total grams, size is 8.5", "Sterling", 8.4),
    ("950 Sterling Filigree Gemstone Pendant", "26.04 total grams", "Sterling", 18.23),
    ("950 Sterling Filigree Wide Bracelet", "total grams23.25, size is 6-7\"", "Sterling", 23.25),
    # The gold is a bail; the jade is the weight.
    ("18K Yellow Gold Fine Jade Pendant", "total grams are 1.67", "18K", None),
    ("14K Tahitian Pearl & Diamond Earring", "total grams are 2.29", "14K", None),
])
def test_the_metal_is_read_right(title, desc, label, grams):
    mi = metal.assess(title, desc)
    assert (mi["label"], mi["metal_grams"]) == (label, grams)


def test_the_comp_search_fixes_the_house_typo():
    assert "Sterling Silver" in pricing.clean_title("Sterlign Silver Men's Obsidian Ring")
