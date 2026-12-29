"""Which gold mines the photo sweep picks, and that identical lots share one
paid look (`pytest -m db`). The model and downloads are stubbed."""

import json
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app import models
from app.database import SessionLocal
from app.main import app
from app.services import photo_check
from app.workers import enrich

pytestmark = pytest.mark.db

client = TestClient(app)
PREFIX = "pytest-photosweep-"
HIBID = (999999931, 999999932)
PHOTO = {"price": 40, "title": "a", "kind": "sold",
         "image": "https://i.ebayimg.com/images/g/a/s-l1600.jpg"}
NO_PHOTO = {"price": 40, "title": "a", "kind": "sold"}


def _clean(db):
    mine = db.query(models.Lot.id).filter(models.Lot.lot_id.like(PREFIX + "%"))
    db.query(models.Enrichment).filter(models.Enrichment.lot_id.in_(mine)).delete(
        synchronize_session=False)
    db.query(models.Lot).filter(models.Lot.lot_id.like(PREFIX + "%")).delete(
        synchronize_session=False)
    db.query(models.Job).filter(models.Job.kind == "photo-golds").delete()
    db.commit()
    db.query(models.Auction).filter(models.Auction.hibid_id.in_(HIBID)).delete()
    db.commit()


@pytest.fixture()
def lots(monkeypatch):
    db = SessionLocal()
    _clean(db)
    now = datetime.now()
    sale, over = (models.Auction(hibid_id=h, name=f"PYTEST photo {h}", imported_at=now,
                                 closing_date=now + timedelta(days=d))
                  for h, d in zip(HIBID, (2, -1)))
    db.add_all([sale, over])
    db.commit()

    def add(key, title, auction=sale, hidden=False, **kw):
        lot = models.Lot(lot_id=PREFIX + key, title=title, auction_id=auction.id,
                         hidden=hidden, fullsize_url="https://x/lot.jpg")
        db.add(lot)
        db.flush()
        db.add(models.Enrichment(**{"lot_id": lot.id, "status": "success", "est_resale": 40,
                                    "roi_status": "GOLD MINE", "comps": [PHOTO], **kw}))
        db.commit()

    add("due", "Swarovski Kris Bear Cupcake Figurine 1016618")
    add("twin", "Swarovski Kris Bear Cupcake Figurine 1016618")
    add("pass", "Coleman 220J Lantern Green", roi_status="PASS")
    add("done", "Zippo Lighter 1968 Slim Brass", photo_check="match")
    add("nophoto", "Pyrex Butterprint Bowl 403 Turquoise", comps=[NO_PHOTO])
    add("hidden", "Lladro Clown Figurine 5472 Jester", hidden=True)
    add("closed", "Hummel Goebel Apple Tree Boy 142", auction=over)
    calls = []
    monkeypatch.setattr(photo_check, "ENABLED", True)
    monkeypatch.setattr(enrich, "_download_image", lambda u: b"x")
    monkeypatch.setattr(photo_check, "ask", lambda c, b: calls.append(b) or json.dumps(
        {"labels": [{"n": 1, "label": "different", "why": "other bear"}]}))
    yield db, calls
    db.rollback()
    _clean(db)
    db.close()


def _state(db):
    db.expire_all()
    return {lot.lot_id[len(PREFIX):]: lot.enrichment.photo_check for lot in
            db.query(models.Lot).filter(models.Lot.lot_id.like(PREFIX + "%")).all()}


def test_the_sweep_checks_only_what_is_due_and_shares_one_look(lots):
    db, calls = lots
    enrich.run_photo_sweep()
    assert _state(db) == {"due": "none", "twin": "none", "pass": None, "done": "match",
                          "nophoto": None, "hidden": None, "closed": None}
    assert len(calls) == 1
    enrich.run_photo_sweep()                    # nothing left to pay for
    assert len(calls) == 1


def test_it_is_queued_once(lots):
    db, _ = lots
    assert enrich.queue_photo_sweep(db) == 2
    reply = client.post("/lots/photo-golds")
    assert (reply.status_code, reply.json()) == (202, {"checking": 2})
    assert db.query(models.Job).filter(models.Job.kind == "photo-golds").count() == 1


def test_the_worker_knows_the_job():
    from app import worker
    assert worker._runner_for("photo-golds") is enrich.run_photo_sweep


def test_the_list_leaves_the_labels_out_and_the_lot_carries_them(lots):
    db, _ = lots
    enrich.run_photo_sweep()
    one = client.get(f"/lots/{PREFIX}due").json()["enrichment"]
    assert one["photo_labels"][0]["label"] == "different"
    rows = {r["lot_id"]: r["enrichment"] for r in client.get("/lots?limit=1000").json()}
    assert rows[PREFIX + "due"]["photo_check"] == "none"
    assert rows[PREFIX + "due"]["photo_labels"] is None
