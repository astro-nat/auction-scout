"""The luxury watch switch."""

import pytest

from app import models
from app.services import gold_rules, luxury
from app.workers import enrich

ROLEX = "Rolex Oyster Perpetual 16013 Datejust 36 Watch"


@pytest.mark.parametrize("title,category", [
    (ROLEX, ""), ("Rolex 18kt Gold 69178 Datejust Lady President", ""),
    ("Rolex 126200 Oyster Perpetual Datejust 36 wDiamond", ""),
    ("Vintage Omega Seamaster Automatic", ""), ("Cartier Tank", "Women's Luxury Watches"),
    ("Tudor Black Bay with box and papers", ""), ("Rolex Submariner w/ Box & Papers", ""),
    ("Breitling Navitimer Chronograph", ""), ("Tag Heuer Carrera, extra links", "Watches"),
    ("Tag Heuer Link Diamond Women's Watch 27mm", ""), ("Rolex Datejust in Original Box", ""),
    ("Rolex Cellini Cestello 18k Rg Manual Women's 26mm", ""),
    ("Cartier Tank Leather Strap Watch", ""), ("Omega Seamaster Automatic Movement", "")])
def test_luxury_watches(title, category):
    assert luxury.is_luxury_watch(title, category)


@pytest.mark.parametrize("title,category", [
    ("Seiko 5 Automatic Watch", "Watches"), ("Citizen Eco-Drive Watch", ""),
    ("Bulova Accutron Watch", ""), ("Rolex Watch Box Green Leather", "Watches"),
    ("Vintage Rolex Submariner Booklet", ""), ("Rolex Jubilee Bracelet Links", ""),
    ("20mm Strap for Omega Seamaster", ""), ("Cartier Love Ring 18K", "Jewelry"),
    ("Omega Enlarger Lens", "Cameras"), ("Tudor Style Chair", "Furniture"),
    ("Rolex Daytona Wall Clock", ""), ("Rolex Style Diver Watch", ""),
    ("Zenith Trans-Oceanic Radio", ""), ("Vintage Rolex Spoon", ""),
    ("Cartier Watch Patent Art 24x36", "Women's Watches"), ("Rolex Watch Strap", ""),
    ("Rolex Submariner Instruction Manual", ""), ("Omega Chain Necklace 14K", "Necklaces")])
def test_everything_else(title, category):
    assert not luxury.is_luxury_watch(title, category)


def _grade(monkeypatch, on, title=ROLEX):
    from app.services import financials
    monkeypatch.setattr(financials, "current_target_roi", lambda: 0.5)
    monkeypatch.setattr(gold_rules, "current",
                        lambda: {**gold_rules.DEFAULTS, "no_luxury_watches": on})
    lot = models.Lot(title=title, description="", category="Men's Luxury Watches",
                     logistics_ease="EASY", source="Pickup", current_bid=6, next_bid=6.5,
                     unreachable_pickup=False)
    e = models.Enrichment(est_resale=3200, comp_count=78, user_overrides=[],
                          price_source="audit-corrected (comps said $5225)")
    enrich._apply_roi(lot, e)
    return e


def test_switch_on_keeps_them_out(monkeypatch):
    e = _grade(monkeypatch, True)
    assert e.roi_status == "PASS" and e.roi_reason == "luxury watch - kept out by your gold mine rules"
    # No advice either, or it comes back as an add-on.
    assert e.max_bid is None and e.est_roi is None and e.profit is None


def test_switch_off_brings_them_back(monkeypatch):
    e = _grade(monkeypatch, False)
    assert e.roi_status == "GOLD MINE" and e.max_bid > 0


def test_a_seiko_never_notices(monkeypatch):
    assert _grade(monkeypatch, True, "Seiko 6139 Chronograph Watch").roi_status == "GOLD MINE"


def test_on_by_default_and_saved_like_the_others():
    assert gold_rules.DEFAULTS["no_luxury_watches"] is True
    assert gold_rules.merge({"no_luxury_watches": False})["no_luxury_watches"] is False
    with pytest.raises(ValueError):
        gold_rules.merge({"no_luxury_watches": "yes"})


@pytest.mark.parametrize("on,kept", [(True, [2]), (False, [1, 2])])
def test_bulk_pricing_skips_them(monkeypatch, on, kept):
    from types import SimpleNamespace as NS
    from app.services import mailer, spend_scope
    monkeypatch.setattr(gold_rules, "current",
                        lambda: {**gold_rules.DEFAULTS, "no_luxury_watches": on})
    monkeypatch.setattr(mailer, "current_size", lambda: (14.5, 20))
    rows = [NS(id=1, title=ROLEX, description="", logistics_ease="EASY", category="Watches"),
            NS(id=2, title="Seiko 5 Watch", description="", logistics_ease="EASY", category="Watches")]
    db = NS(query=lambda *a: NS(filter=lambda *b: NS(all=lambda: rows)))
    assert spend_scope._can_be_gold(db, [1, 2]) == (kept, 2 - len(kept))
