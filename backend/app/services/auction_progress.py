"""How far along each auction is: the "Priced 80 of 118" in its header.

One definition for the auction list and for /status, so the number doesn't
jump when a run starts or ends. Counts the lots still worth buying from: not
hidden, not out of reach, not closed."""

from datetime import datetime

from sqlalchemy import and_, case, func, or_
from sqlalchemy.orm import Session

from .. import models


def counts(db: Session, auction_ids: list[int] | None = None) -> dict[int, dict]:
    e = models.Enrichment
    q = (db.query(models.Lot.auction_id,
                  func.count(models.Lot.id),
                  func.count(e.est_resale),
                  func.count(case((e.roi_status == "GOLD MINE", 1))),
                  func.count(case((e.status == "queued", 1))))
           .join(e, e.lot_id == models.Lot.id)
           .filter(models.Lot.auction_id.isnot(None),
                   models.Lot.hidden.isnot(True),
                   models.Lot.unreachable_pickup.isnot(True),
                   or_(models.Lot.closes_at.is_(None),
                       models.Lot.closes_at >= datetime.now())))
    if auction_ids is not None:
        if not auction_ids:
            return {}
        q = q.filter(models.Lot.auction_id.in_(auction_ids))
    return {aid: {"open": n, "priced": priced, "gold": gold, "queued": queued}
            for aid, n, priced, gold, queued in q.group_by(models.Lot.auction_id)}


def running(db: Session, active_jobs: list[dict]) -> dict[int, dict]:
    """The auctions being worked on right now."""
    ids = {a for j in active_jobs for a in (j.get("auctions") or [])}
    ids |= {r[0] for r in db.query(models.Lot.auction_id)
            .join(models.Enrichment, models.Enrichment.lot_id == models.Lot.id)
            .filter(and_(models.Enrichment.status == "queued",
                         models.Lot.auction_id.isnot(None))).distinct()}
    return counts(db, sorted(ids))
