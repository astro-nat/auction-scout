"""Group lots under a BOLO-only import (`pytest -m db`).

They follow the same rule as anything else: the title has to name something
on the list. They used to come in on a category word alone ("Lot of
Assorted Cameras"), which on 2026-12-29 let in 756 of 6,384 lots, down to
bags of elastics and cases of dog treats.
"""

from datetime import datetime, timezone

import pytest

from app import models
from app.database import SessionLocal
from app.workers.import_all import save_lots

pytestmark = pytest.mark.db

TEST_HIBID = 999999971


def _lot(lot_id, title):
    return {
        "lot_id": lot_id, "title": title, "category": "General",
        "description": "", "current_bid": 1, "next_bid": 2, "bid_count": 0,
        "est_cost": 1.15, "status": "OPEN", "time_left": "2d", "closes_at": None,
        "lot_number": None, "estimate_low": None, "estimate_high": None,
        "source": "Ship", "logistics_ease": "EASY", "unreachable_pickup": False,
        "lot_link": None, "thumbnail_url": None, "hd_thumbnail_url": None,
        "fullsize_url": None, "image_count": 0,
    }


@pytest.fixture
def auction():
    db = SessionLocal()
    a = models.Auction(hibid_id=TEST_HIBID, name="boxlot-test",
                       imported_at=datetime.now(timezone.utc))
    db.add(a)
    db.commit()
    yield db, a
    ids = [r[0] for r in db.query(models.Lot.id)
                           .filter(models.Lot.auction_id == a.id).all()]
    if ids:
        db.query(models.Enrichment).filter(
            models.Enrichment.lot_id.in_(ids)).delete(synchronize_session=False)
    db.query(models.Lot).filter(models.Lot.auction_id == a.id).delete(
        synchronize_session=False)
    db.query(models.Auction).filter(models.Auction.id == a.id).delete(
        synchronize_session=False)
    db.commit()
    db.close()


def _kept(db, a):
    return sorted(r[0] for r in db.query(models.Lot.title)
                                  .filter(models.Lot.auction_id == a.id).all())


def test_a_group_lot_that_names_a_brand_is_kept_and_the_rest_are_not(auction):
    db, a = auction
    created, _, _ = save_lots(db, a, [
        _lot("bx-1", "Lot of 3 Swarovski Crystal Figurines"),
        _lot("bx-2", "Box of Sterling Earrings"),
        _lot("bx-3", "Lot of Assorted Cameras and Lenses"),
        _lot("bx-4", "Case of 12 bags of Beef dog treats"),
        _lot("bx-5", "Collection of Fashion Jewelry"),
        _lot("bx-6", "McIntosh MC275 Tube Amplifier"),
    ], bolo_only=True)
    assert created == 3
    assert _kept(db, a) == ["Box of Sterling Earrings",
                            "Lot of 3 Swarovski Crystal Figurines",
                            "McIntosh MC275 Tube Amplifier"]


def test_a_full_import_still_keeps_every_group_lot(auction):
    db, a = auction
    created, _, _ = save_lots(db, a, [
        _lot("bx-7", "Lot of Assorted Cameras and Lenses")], bolo_only=False)
    assert created == 1
