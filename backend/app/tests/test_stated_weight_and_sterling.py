"""Gold weights that weren't, and sterling priced as gold: the gold mine
audit of 2026-12-29 (HiBid 805717 and 799226)."""

import pytest

from app import models
from app.services import jewelry, metal
from app.workers import enrich


@pytest.mark.parametrize("text,grams", [
    ("Size: 7 Gram Weight: 2.65 362174-256", 2.65),
    ("Sterling Silver TR582-131GR Inv # - 308200", None),
    ("14K-3.2g ring", 3.2), ("S925-5g ring", 5.0), ("Weight: 5 grams, size 7", 5.0),
    ("size is 5.75, total grams are 2.13", 2.13), ("10k(1.6g), emerald (1.5ct)", 1.6)])
def test_which_number_is_the_weight(text, grams):
    assert metal._grams(text) == grams


def test_stones_are_not_gold():
    mi = metal.assess("$2100, 10k(21g), natural tanzanite (95ct) necklac", "")
    assert mi["grams"] == 21 and mi["metal_grams"] == pytest.approx(2.0)
    # A small stone changes nothing, and a fraction is not eight carats.
    assert metal.assess("10k(1.6g), emerald (1.5ct) ring", "")["metal_grams"] == 1.12
    assert metal.assess("14k Gold Ring", "one 1/8ct diamond. 1.9g")["metal_grams"] == 1.33


def test_amber_over_a_gold_rings_description():
    assert metal.assess("$600, (10.4g), Baltic amberpendant, retail value $600",
                        "This 10K gold ring. Crafted in 10K gold weighing 1.7g") is None
    assert metal.assess("10K Baltic amberpendant 10.4g", "")["metal_grams"] is None


STERLING = "Sterling Silver, Natural Diamond"


@pytest.mark.parametrize("comp,fits", [
    ("18ct gold diamond pink sapphire cluster ring", False),
    ("Yellow gold Pink Sapphire Diamond Ring", False),
    ("14KY Natural Diamond Round Cluster Ring", False),
    ("Vintage Pt900 Natural Sapphire Diamond Ring", False),
    ("0.96 Ct Princess Diamond Engagement Ring K SI1", False),
    ("Sterling Silver Natural Diamond Cluster Ring", True),
    ("Diamond Ring 925 Silver Rose Gold Finish", True),
    ("Lab Diamond Ring 14K White Gold Plated", True)])
def test_what_can_price_a_sterling_diamond_ring(comp, fits):
    title = "Brilliant Diamond Cluster Ring"
    assert jewelry.comp_fits(jewelry.assess(title, STERLING), comp, title) is fits


def test_the_same_item_needs_no_metal_word():
    title = "Oval 4.36 ct Pink Sapphire & Natural Diamond Ring"
    info = jewelry.assess(title, STERLING)
    assert jewelry.comp_fits(info, title + ' "Lab Created"', title)


def test_plain_silver_and_real_gold_keep_quiet_comps():
    t = "Navajo Turquoise Cuff Bracelet"
    assert jewelry.comp_fits(jewelry.assess(t, "Sterling"), "Vintage Navajo Turquoise Cuff", t)
    t = "14K Gold Diamond Ring"
    assert jewelry.comp_fits(jewelry.assess(t, ""), "Diamond Ring Round Brilliant", t)


def _grade(title, desc, comps, resale, **e):
    lot = models.Lot(title=title, description=desc, category="Rings", logistics_ease="EASY",
                     source="Ship", current_bid=18, next_bid=18.5, unreachable_pickup=False)
    en = models.Enrichment(**{**dict(est_resale=resale, comp_count=len(comps), user_overrides=[],
                                     price_source="audit-corrected (comps said $1162)",
                                     gold_check="corrected",
                                     comps=[{"title": t, "price": p} for p, t in comps]), **e})
    enrich._apply_roi(lot, en)
    return en


def test_an_ai_markdown_does_not_rescue_gold_comps():
    e = _grade("Brilliant Diamond Cluster Ring", STERLING,
               [(949, "18ct gold diamond ring"), (825, "Yellow gold diamond ring")], 300)
    assert e.roi_status == "PASS"
    assert e.roi_reason == "silver, but priced from gold or unnamed-metal sales (2 of 2)"


def test_nor_beat_the_sales_that_do_match():
    t = "Oval 4.36 ct Pink Sapphire & Natural Diamond Ring"
    comps = [(3488, "Pink Sapphire Diamond Heart Ring GIA"), (5488, "Pink Sapphire Diamond Ring GIA"),
             (90, t + " Lab Created"), (47.79, "4.36ct Pink Sapphire Diamond Sterling Silver Ring")]
    e = _grade(t, STERLING, comps, 225)
    assert e.roi_status == "PASS" and "sold for $90 at most" in e.roi_reason
    assert _grade(t, STERLING, comps, 225, user_overrides=["est_resale"]).roi_status == "GOLD MINE"


@pytest.mark.parametrize("old,kept", [(232.86, None), (62.0, "confirmed")])
def test_a_confirmation_built_on_phantom_gold_is_dropped(monkeypatch, old, kept):
    monkeypatch.setattr(metal, "spot", lambda: {"gold": 3500.0, "silver": 40.0})
    e = _grade("10kt Rose Gold Cushion Cut Diamond Ring", "Size: 7 Gram Weight: 2.65",
               [(200, "10kt rose gold diamond ring"), (265, "10kt gold diamond ring")], 265,
               price_source="sold (SoldComps)", gold_check="confirmed", melt_value=old)
    assert float(e.metal_grams) == 2.65 and e.gold_check == kept


@pytest.mark.parametrize("text,grams", [
    ("5/8 inch wide.  .8g.", 0.8), ("wide..8g", 0.8), ("(.92g)", 0.92), ("0.8g", 0.8),
    ("grams are .8", 0.8), ("total grams: .95", 0.95), ("7.8g", 7.8), ("size 6 1.5g", 1.5),
    (".925 grams are 5.2", 5.2), ("sterling .925 5.2g", 5.2), ("wide.8g", None),
    ("at widest point.5.2g", 5.2), ("Size 8.25.12.5g", 12.5), ("weight of5.33 g", 5.33),
    (".5 dwt", 0.78)])
def test_under_a_gram(text, grams):
    assert metal._grams(text) == grams


@pytest.mark.parametrize("title,desc,metal_grams", [
    ("Baroque Multi Color Akoya Pearl Bracelet in 14k Yellow Gold",
     "8.25 inches long. Hand knotted. Decorative bead clasp. 25.7g.", None),
    ("Jade Bracelet in 14k Gold", "Hand-knotted, 20g", None),
    ("Freshwater Pearl Bracelet in 14k Gold", "20g", None),
    ("Garnet & Pearl Bracelet in 14k Gold", "5g", 3.5),
    ("Freshwater Pearl Bangle in 14k Yellow Gold", "10g", 7.0),
    ("Knot Bracelet in 14k Yellow Gold", "a knotted design, 10g", 10.0),
    ("Diamond Tennis Bracelet in 14k Gold", "10g", 7.0)])
def test_strung_pearls_are_not_gold(title, desc, metal_grams):
    assert metal.assess(title, desc)["metal_grams"] == metal_grams


def test_the_love_charm_is_not_a_gold_mine(monkeypatch):
    monkeypatch.setattr(metal, "spot", lambda: {"gold": 3500.0, "silver": 40.0})
    e = _grade("Love Pendant or Charm in 14k Yellow Gold", "5/8 inch wide.  .8g.",
               [(200, "14k gold heart charm"), (190, "14K gold heart pendant")], 126.09,
               price_source="active (eBay)", gold_check="confirmed", melt_value=531.52)
    assert float(e.metal_grams) == 0.8 and float(e.melt_value) < 60 and e.gold_check is None
