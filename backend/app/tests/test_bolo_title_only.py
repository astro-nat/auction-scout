"""A brand word on its own has to be in the item's title. Pure.

2026-12-29: three Acura sun shades ("Accordion-fold design") were tagged as
musical instruments. 60 of 284 tags across eight sales rested on a brand
word that appeared only in the description, and most were wrong.
"""

import pytest

from app import models
from app.services.bolo import BoloMatcher
from app.workers.enrich import apply_bolo_match

m = BoloMatcher()


def _brand(title, description):
    return (m.match(title, description) or {}).get("brand")


@pytest.mark.parametrize("title,description", [
    ("2014-2020 Acura MDX Windshield Sun Shade",
     "Blocks harmful UV rays. Easy to Use & Store: Accordion-fold design with a handy strap."),
    ("Blue Collapsible Folding Utility Wagon Cart", "Folds flat like an accordion for storage."),
    ("Clear Plastic Storage Bin with Black Latches", "The lid has a snap-on closure."),
])
def test_a_brand_word_in_the_description_is_not_a_match(title, description):
    assert _brand(title, description) is None


@pytest.mark.parametrize("title,description,brand", [
    # The word is in the title.
    ("Vintage Accordion with Case", "", "Musical instruments (general)"),
    ("Student Violin with Bow", "Needs strings.", "Musical instruments (general)"),
    # A shortened title, repeated in full on the "Title:" line.
    ("Full Size Instrument Bundle for Begin",
     "Title: Full Size Instrument Bundle for Beginners, Violin Condition: New in Open Box",
     "Musical instruments (general)"),
    # A purity stamp is usually only in the description.
    ("Taxco Montero Black Onyx Necklace", "Marked .925, 24 grams.", "Sterling silver"),
])
def test_real_ones_still_match(title, description, brand):
    assert _brand(title, description) == brand


def test_only_the_title_line_counts_as_title():
    desc = "Title: Car Sun Shade Condition: New Description: accordion fold design"
    assert _brand("Car Sun Shade", desc) is None


def test_brand_plus_model_in_the_description_still_matches():
    assert _brand("Pop! Lightyear Sox", "Funko POP! Disney Pixar Lightyear: SOX #1213") == "Funko Pop"


def test_the_same_words_split_differently_are_cached_apart():
    # Joined, both read "student violin outfit".
    assert _brand("Student violin", "outfit") == "Musical instruments (general)"
    assert _brand("Student", "violin outfit") is None
    assert _brand("Student violin", "outfit") == "Musical instruments (general)"


def _tagged(**kw):
    return models.Enrichment(bolo_brand="Musical instruments (general)", bolo_tier="3",
                             bolo_category="musical_instrument", bolo_confidence="alias_only",
                             target_buy_price=150, ship_class="local_pickup", **kw)


def test_an_outdated_tag_is_cleared():
    e = _tagged()
    assert apply_bolo_match(e, "Acura MDX Sun Shade", "Accordion-fold design") is False
    assert (e.bolo_brand, e.bolo_category, e.bolo_tier, e.bolo_confidence,
            e.target_buy_price, e.ship_class) == (None,) * 6


def test_a_tag_you_set_by_hand_stays():
    e = _tagged()
    apply_bolo_match(e, "Acura MDX Sun Shade", "Accordion-fold design", {"bolo_brand"})
    assert e.bolo_brand == "Musical instruments (general)"


def test_a_regrade_leaves_the_authentication_flag_alone():
    e = _tagged(auth_required=True)
    assert apply_bolo_match(e, "Student Violin", "", {"auth_required"}) is True
    assert e.auth_required is True
