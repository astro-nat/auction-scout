"""The sold listing's photo and offer mark, kept with each comp. Pure."""

import pytest

from app.services import pricing

PHOTO = "https://i.ebayimg.com/images/g/abc/s-l1600.jpg"


@pytest.mark.parametrize("item,image,offer", [
    ({"fullResThumbnailUrl": PHOTO, "bestOfferAccepted": True}, PHOTO, True),
    ({"fullResThumbnailUrl": f" {PHOTO} ", "bestOfferAccepted": False}, PHOTO, False),
    ({"bestOfferAccepted": "true"}, None, True),
    ({"bestOfferAccepted": "False"}, None, False),
    ({"bestOfferAccepted": "maybe"}, None, None),
    ({"fullResThumbnailUrl": ""}, None, None),
    ({"fullResThumbnailUrl": "javascript:alert(1)"}, None, None),
    ({"fullResThumbnailUrl": "http://i.ebayimg.com/a.jpg"}, None, None),
    ({"fullResThumbnailUrl": ["x"]}, None, None),
    ({"fullResThumbnailUrl": "https://" + "a" * 600}, None, None),
    ({}, None, None),
])
def test_listing_extras(item, image, offer):
    assert pricing.listing_extras(item) == {"image": image, "offer": offer}


def _price(monkeypatch, extras):
    title = "Coleman 220J Double Mantle Lantern"
    comps = [{"price": 40.0 + i, "title": title, "url": None, "date": None, "kind": "sold",
              **(extras if i % 2 else {})} for i in range(8)]
    monkeypatch.setattr(pricing, "_soldcomps_lookup", lambda q, count=120: comps)
    return pricing.lookup_comps(title)


def test_the_lot_keeps_them_and_the_price_does_not_move(monkeypatch):
    """Comps cached before this carry neither, and must still price the same."""
    plain = _price(monkeypatch, {})
    got = _price(monkeypatch, {"image": PHOTO, "offer": True})
    assert {(c["image"], c["offer"]) for c in got["comps"]} == {(PHOTO, True), (None, None)}
    for k in ("est_resale", "price_low", "price_high", "comp_count", "price_source"):
        assert got[k] == plain[k]
