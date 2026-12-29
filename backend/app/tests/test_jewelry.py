"""Costume, plated and simulated pieces are priced by their own kind."""

import pytest

from app.services import jewelry, pricing

SAPPHIRE = "Round 7.00ct White Sapphire Classic Ring"
SAPPHIRE_DESC = (
    "Size: 6. This Contemporary Eternity Ring Features A Mix Of 2 Mm And 1 Mm Round White "
    "Sapphire Stones. Crafted From 925 Sterling Silver And Lead-free Brass Alloy, And Finished "
    "With Rhodium Plating. Believed To Be Simulated Gemstones.")


def m(title, desc="", cat=None):
    info = jewelry.assess(title, desc, cat)
    return info and info["metal"]


@pytest.mark.parametrize("title,desc,want", [
    (SAPPHIRE, SAPPHIRE_DESC, "base"),
    ("Vintage Trifari Rhinestone Brooch", "", "base"),
    ("Gold Tone Chain Necklace", "", "coated"),
    ("14K Gold Filled Fine Onyx Antique Ring", "top is solid 14k", "coated"),
    ("14K Onyx Ring", "Signed and tested, shank is gold filled", "coated"),
    ("Sterling Frog Pin Pendant", "gold vermeil accents", "silver"),
    ("Navajo Sterling Cuff", "copper and brass accents", "silver"),
    ("Blue Topaz Ring", "925 sterling silver, nickel free", "silver"),
    ("Copper Cuff Bracelet", "", "base"),
    ("14k Gold-pl. .60ct White Topaz Crisscross Ring", "", "coated"),
    ("18k Goldpl 2.86ct Ruby Cocktail Ring", "", "coated"),
    ("14k Gold Ip Pear 10.21ct Champagne Topaz Ring", "Made With Stainless Steel", "coated"),
    ("14K Gold Heart Ring", "Crafted from high-quality brass", "coated"),
    ("Vintage Martini Glass Charm", "In _k Yellow Gold. 3.0g.", "gold"),
    ("Necklace", "Rose Gold/ Brass", "base"),
    ("Topaz & Spinel Earrings", "Rhodium-plated .925 Sterling Silver", "silver"),
    ("Ruby Split Shank Ring", "Made With 925 Sterling Silver, Plated With Rhodium And Ruthenium", "silver"),
    ("14K White Gold Ring", "Finished with rhodium plating", "gold"),
    ("14K Rose Gold Ring", "gold alloyed with copper", "gold"),
    ("10K Gold Ring", "Tested, not plated", "gold"),
    ("Sterling & 14K Cable Bracelet", "", "gold"),
    ("Pretty Blue Ring", "", "unstated"),
])
def test_reads_what_it_is_made_of(title, desc, want):
    assert m(title, desc) == want


@pytest.mark.parametrize("title", [
    "Solid Brass Table Lamp", "Rolex Datejust Watch", "Ring Doorbell Camera",
    "Vintage Keychain Lot", "Stihl Chain Saw", "Jewelry Box With Mirror"])
def test_leaves_everything_else_alone(title):
    assert jewelry.assess(title, "brass and gold plated") is None


def test_the_hibid_category_counts_as_saying_jewelry():
    assert m("3.33ct Zambian Emerald", ".925 Sterling Silver", "Rings") == "silver"


@pytest.mark.parametrize("comp", [
    "7.00Ct Round Natural Diamond Tennis Necklace 15 inch 14K White Gold",
    "IGI 7.00Ct Radiant-cut Lab Grown Diamond Solitaire Wedding Ring 14K White Gold",
    "18K Gold Sapphire Ring", "Platinum 950 Sapphire Ring",
    "925 Sterling Silver Natural Sapphire Ring Size 6"])
def test_better_pieces_cannot_price_a_simulated_one(comp):
    assert not jewelry.comp_fits(jewelry.assess(SAPPHIRE, SAPPHIRE_DESC), comp)


@pytest.mark.parametrize("comp", [
    "925 Silver Simulated White Sapphire Eternity Ring Size 6",
    "14K Gold Plated CZ Eternity Ring", "3Ct Halo Ring 14k Rose Gold Finish CZ",
    "Rhodium Plated Eternity Band Size 6"])
def test_its_own_kind_can(comp):
    assert jewelry.comp_fits(jewelry.assess(SAPPHIRE, SAPPHIRE_DESC), comp)


def test_natural_stones_in_silver_keep_silver_comps():
    info = jewelry.assess("Natural 3.33ct Zambian Emerald & White Zircon Ring",
                          ".925 Sterling Silver, accented with synthetic white zircon")
    assert info == {"metal": "silver", "imitation": False}
    assert jewelry.comp_fits(info, "Natural Emerald Oval Sterling Silver Ring")
    assert not jewelry.comp_fits(info, "Emerald Ring 14K Gold")


def test_real_stones_with_cz_accents_are_real():
    d = "Contains two 6mm high quality natural Sapphire gemstones. Also fourteen CZ gemstones"
    assert not jewelry.assess("Sapphire Flower Earrings in 18k Yellow Gold", d)["imitation"]
    lab = "2 round cut lab created genuine Pink Sapphire gemstones"
    assert jewelry.assess("Lab Pink Sapphire Earrings in Sterling", lab)["imitation"]


def test_gold_pl_has_no_melt_value():
    from app.services import metal
    assert metal.assess("14k Gold-pl. White Topaz Ring", "Weight 5.2 grams") is None


def test_real_gold_is_untouched():
    info = jewelry.assess("14K Yellow Gold Diamond & Garnet Earrings", "tested, 2.17 grams")
    assert jewelry.comp_fits(info, "14K Gold Garnet Diamond Stud Earrings")


def _sold(monkeypatch, titles):
    monkeypatch.setattr(pricing, "_soldcomps_lookup", lambda q, count=120: [
        {"price": p, "title": t} for p, t in titles])
    monkeypatch.setattr(pricing, "_active_lookup", lambda q: [])


DIAMONDS = [(3192, "7.00ct Round White Diamond Classic Ring 14K White Gold"),
            (2583, "7.00ct Round White Sapphire Classic Ring 14K White Gold"),
            (2300, "7.00ct Round White Sapphire Classic Ring 18K Gold")]


def test_the_ring_that_was_a_2441_gold_mine(monkeypatch):
    _sold(monkeypatch, DIAMONDS)
    info = jewelry.assess(SAPPHIRE, SAPPHIRE_DESC)
    assert pricing.lookup_comps(SAPPHIRE, info)["est_resale"] is None
    _sold(monkeypatch, DIAMONDS + [
        (p, f"Round 7.00ct White Sapphire Classic Ring simulated 925 v{p}") for p in (14, 15, 16)])
    assert pricing.lookup_comps(SAPPHIRE, info)["est_resale"] == 15


def test_a_shortened_search_still_needs_the_stone(monkeypatch):
    """The short wording drops "Emerald"; the comps must not."""
    _sold(monkeypatch, [(p, "Natural 3.33ct Green Ring Diamond") for p in (400, 410, 420)])
    title = "Natural 3.33ct Zambian Emerald & White Zircon Ring"
    assert pricing.lookup_comps(title)["est_resale"] is None


def test_saved_comps_are_judged_on_a_regrade():
    info = jewelry.assess(SAPPHIRE, SAPPHIRE_DESC)
    why = jewelry.wrong_comps(info, [{"title": t} for _, t in DIAMONDS])
    assert why.startswith("costume jewelry with simulated stones") and "3 of 3" in why
    assert jewelry.wrong_comps(info, [{"title": "CZ ring 925"}, {"title": DIAMONDS[0][1]}]) is None
    assert jewelry.wrong_comps(info, None) is None
    assert jewelry.wrong_comps(None, [{"title": DIAMONDS[0][1]}]) is None


def _graded(source, desc=SAPPHIRE_DESC, comps=DIAMONDS, **e):
    from types import SimpleNamespace as NS
    from app import models
    from app.workers.enrich import _apply_roi
    lot = models.Lot(title=SAPPHIRE, description=desc, category="Rings", current_bid=11, next_bid=12,
                     logistics_ease="EASY", source="Pickup")
    row = models.Enrichment(est_resale=2441.49, comp_count=len(comps), price_source=source,
                            comps=[{"title": t, "price": p, "kind": "sold"} for p, t in comps],
                            user_overrides=e.pop("user_overrides", []), **e)
    _apply_roi(lot, row)
    return row


@pytest.mark.parametrize("source", ["sold (SoldComps)", "audit-corrected (comps said $3,100)"])
def test_grading_refuses_it(source):
    e = _graded(source)
    assert e.roi_status == "PASS" and e.max_bid is None and e.est_roi is None
    assert e.roi_reason.startswith("costume jewelry with simulated stones")
    assert e.metal_label == "Costume" and e.melt_value is None


def test_costume_can_still_be_a_gold_mine_on_costume_sales():
    signed = [(p, "Simulated White Sapphire Eternity Ring signed designer") for p in (140, 150, 160)]
    e = _graded("sold (SoldComps)", comps=signed)
    assert e.roi_reason is None and e.roi_status == "GOLD MINE"


def test_your_own_value_stands():
    e = _graded("sold (SoldComps)", user_overrides=["est_resale"])
    assert "priced from" not in (e.roi_reason or "") and e.max_bid is not None


EMERALD = "Natural 3.33ct Zambian Emerald & White Zircon Ring"
OTHER_STONES = [(2400, "14k WG Cushion Cut LabGrown Diamond 3.33ct Ring"),
                (264, "Yellow Gold 3.33ct Pear-Shape Smoky Quartz Halo Ring"),
                (51, "3.33ct Cushion Natural Green Sapphire"),
                (39, "3.33ct Blue White Moissanite Solitaire Ring")]


def _comps(pairs):
    return [{"title": t, "price": p, "kind": "sold"} for p, t in pairs]


def test_saved_comps_of_other_stones_are_caught():
    why = pricing.wrong_stones(EMERALD, _comps(OTHER_STONES), 4)
    assert why == "priced from sales of other stones (4 of 4 don't say emerald)"
    assert pricing.wrong_stones("Sterling Ring", _comps(OTHER_STONES), 4) is None
    assert pricing.wrong_stones(EMERALD, None, 0) is None


def test_unsaved_comps_get_the_benefit_of_the_doubt():
    mixed = _comps(OTHER_STONES + [(60, "Emerald Sterling Ring")])
    assert pricing.wrong_stones(EMERALD, mixed, 5)
    assert pricing.wrong_stones(EMERALD, mixed, 40) is None
    assert pricing.wrong_stones(EMERALD, _comps(OTHER_STONES), 40)


@pytest.mark.parametrize("title,gated", [(EMERALD, True), ("Emerald Green Glass Lamp", False)])
def test_grading_checks_the_stone_on_jewelry_only(title, gated):
    from app import models
    from app.workers.enrich import _apply_roi
    lot = models.Lot(title=title, description="", category="", current_bid=11, next_bid=12,
                     logistics_ease="EASY", source="Pickup")
    e = models.Enrichment(est_resale=157.5, comp_count=4, price_source="sold (SoldComps)",
                          comps=_comps(OTHER_STONES[1:] * 2), user_overrides=[])
    _apply_roi(lot, e)
    assert ("other stones" in (e.roi_reason or "")) is gated
    if gated:
        assert e.roi_status == "PASS" and e.max_bid is None
