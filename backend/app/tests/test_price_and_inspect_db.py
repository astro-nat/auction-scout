"""One press prices an auction and then AI-inspects it (`pytest -m db`).

No comps and no AI here: the lookup is stubbed, and the AI step is only ever
queued. The rows are given no worker, so nothing picks them up - they are
created, checked and deleted under a job kind the test runs itself."""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import models
from app.database import SessionLocal
from app.main import app
from app.routers import enrichment as router_mod
from app.services import auction_progress, jobs, pricing
from app.workers import enrich

pytestmark = pytest.mark.db
client = TestClient(app)
SALE = 999999861
FOUND = {"est_resale": 60, "price_low": 50, "price_high": 70, "comp_count": 6,
         "price_source": "sold (SoldComps)", "comps": []}
JOB = "test-pni-job"


@pytest.fixture
def sale(monkeypatch):
    db = SessionLocal()

    def clean():
        db.rollback()
        db.query(models.Job).filter(models.Job.id == JOB).delete()
        for a in db.query(models.Auction).filter(models.Auction.hibid_id == SALE).all():
            ids = [r[0] for r in db.query(models.Lot.id).filter(models.Lot.auction_id == a.id)]
            if ids:
                for m in (models.PriceObservation, models.Enrichment):
                    db.query(m).filter(m.lot_id.in_(ids)).delete(synchronize_session=False)
                db.query(models.Lot).filter(models.Lot.id.in_(ids)).delete(synchronize_session=False)
            db.delete(a)
        db.commit()
    clean()
    a = models.Auction(hibid_id=SALE, name="price and inspect", imported_at=datetime.now(timezone.utc),
                       closing_date=datetime.now() + timedelta(days=3))
    db.add(a)
    db.flush()
    ids = {}
    soon, past = datetime.now() + timedelta(hours=5), datetime.now() - timedelta(hours=1)
    for lid, value, closes, hidden in [("pni-new1", None, soon, False), ("pni-new2", None, soon, False),
                                       ("pni-priced", 40, soon, False), ("pni-closed", None, past, False),
                                       ("pni-hidden", 40, soon, True)]:
        lot = models.Lot(lot_id=lid, auction_id=a.id, title=f"Widget {lid}", current_bid=2,
                         closes_at=closes, hidden=hidden)
        db.add(lot)
        db.flush()
        db.add(models.Enrichment(lot_id=lot.id, status="pending", est_resale=value, user_overrides=[]))
        ids[lid] = lot.id
    db.commit()
    monkeypatch.setattr(pricing, "lookup_comps", lambda *a, **k: dict(FOUND))
    monkeypatch.setattr(pricing, "retail_from_title", lambda *a, **k: None)
    monkeypatch.setattr(enrich, "GOLD_CHECK", False)
    monkeypatch.setattr(enrich, "_share_quietly", lambda *a, **k: None)
    yield db, a.id, ids
    clean()
    db.close()


def _status(db, ids):
    db.expire_all()
    rows = dict(db.query(models.Enrichment.lot_id, models.Enrichment.status)
                .filter(models.Enrichment.lot_id.in_(ids.values())).all())
    return {k: rows[v] for k, v in ids.items()}


def _job(db, auction_id, lot_ids, **payload):
    db.add(models.Job(id=JOB, kind="reprice", label="test", total=len(lot_ids), state="running",
                      claimed_by="test", heartbeat_at=datetime.now(timezone.utc),
                      payload={"lot_ids": lot_ids, "auctions": [auction_id], **payload}))
    db.commit()


def test_it_prices_the_unpriced_and_queues_the_priced(sale, monkeypatch):
    db, auction_id, ids = sale
    sent = []
    monkeypatch.setattr(router_mod.jobs, "enqueue", lambda *a, **k: sent.append(k) or JOB)
    r = client.post("/lots/price-and-inspect", json={"lot_ids": list(ids)}).json()
    assert (r["pricing"], r["inspecting"], r["job_id"]) == (2, 1, JOB)
    assert sent[0]["payload"] == {"lot_ids": [ids["pni-new1"], ids["pni-new2"]],
                                  "then_inspect": True, "auctions": [auction_id]}
    assert [k for k, v in _status(db, ids).items() if v == "queued"] == ["pni-priced"]


def test_the_run_inspects_what_it_priced(sale):
    db, auction_id, ids = sale
    new = [ids["pni-new1"], ids["pni-new2"]]
    _job(db, auction_id, new, then_inspect=True)
    enrich.run_reprice(new, resume_job_id=JOB)
    s = _status(db, ids)
    assert s["pni-new1"] == s["pni-new2"] == "queued"
    assert jobs.get(JOB) is None


def test_a_plain_reprice_spends_nothing_on_ai(sale):
    db, auction_id, ids = sale
    _job(db, auction_id, [ids["pni-new1"]])
    enrich.run_reprice([ids["pni-new1"]], resume_job_id=JOB)
    assert _status(db, ids)["pni-new1"] == "pending"


def test_a_lot_with_no_price_found_is_not_inspected(sale, monkeypatch):
    db, auction_id, ids = sale
    monkeypatch.setattr(pricing, "lookup_comps", lambda *a, **k: {k: None for k in FOUND} | {"comp_count": 0})
    _job(db, auction_id, [ids["pni-new1"]], then_inspect=True)
    enrich.run_reprice([ids["pni-new1"]], resume_job_id=JOB)
    assert _status(db, ids)["pni-new1"] == "pending"


def test_a_lot_already_bid_past_its_max_is_not_inspected(sale):
    db, auction_id, ids = sale
    db.query(models.Lot).filter_by(id=ids["pni-new1"]).update({"current_bid": 500, "next_bid": 510})
    db.commit()
    both = [ids["pni-new1"], ids["pni-new2"]]
    _job(db, auction_id, both, then_inspect=True)
    enrich.run_reprice(both, resume_job_id=JOB)
    s = _status(db, ids)
    assert (s["pni-new1"], s["pni-new2"]) == ("pending", "queued")


def test_a_cancelled_run_inspects_nothing(sale):
    db, auction_id, ids = sale
    _job(db, auction_id, [ids["pni-priced"]], then_inspect=True)
    jobs.cancel(JOB)
    assert enrich._inspect_priced(db, JOB, [ids["pni-priced"]]) == 0
    assert _status(db, ids)["pni-priced"] == "pending"


def test_stop_ends_this_auction_only_and_spares_the_lot_in_hand(sale):
    db, auction_id, ids = sale
    _job(db, auction_id, [ids["pni-new1"]], then_inspect=True)
    for lid, claimed in (("pni-priced", None), ("pni-new2", datetime.now(timezone.utc))):
        db.query(models.Enrichment).filter_by(lot_id=ids[lid]).update(
            {"status": "queued", "queued_task": "enrich", "claimed_at": claimed})
    db.commit()
    r = client.post("/lots/stop-run", json={"auction_id": auction_id + 100000}).json()
    assert r == {"jobs_stopped": 0, "lots_unqueued": 0}
    r = client.post("/lots/stop-run", json={"auction_id": auction_id}).json()
    assert r == {"jobs_stopped": 1, "lots_unqueued": 1}
    s = _status(db, ids)
    assert (s["pni-priced"], s["pni-new2"]) == ("pending", "queued")
    assert jobs.is_cancelled(JOB)


def test_stopping_a_job_nobody_started_removes_it(sale):
    db, auction_id, ids = sale
    _job(db, auction_id, [ids["pni-new1"]])
    db.query(models.Job).filter(models.Job.id == JOB).update({"state": "pending"})
    db.commit()
    assert jobs.cancel(JOB)
    assert jobs.get(JOB) is None


def test_progress_counts_open_lots_and_matches_the_auction_list(sale):
    db, auction_id, ids = sale
    at = auction_progress.counts(db, [auction_id])[auction_id]
    assert at == {"open": 3, "priced": 1, "gold": 0, "queued": 0}
    row = next(a for a in client.get("/auctions").json() if a["id"] == auction_id)
    assert (row["lots_open"], row["lots_priced"]) == (3, 1)
    _job(db, auction_id, [ids["pni-new1"]])
    assert auction_id in auction_progress.running(db, jobs.active())
