"""Auction discovery + lot import.

POST /auctions/scan          — discover open HiBid auctions near a zip, upsert them
POST /auctions/{id}/import   — pull all open lots for one auction into Postgres
POST /auctions/{id}/enrich-all — queue enrichment for every un-enriched lot
GET  /auctions               — list what we know about
"""

from datetime import datetime, timezone  # noqa: F401 — datetime used in filters
from typing import List

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException

from .. import models, schemas
from ..database import get_db
from ..services import dismissed, favorites, hibid, jobs
from ..services import drive, open_state, shipping
from sqlalchemy import or_, and_, func
from sqlalchemy.orm import Session

router = APIRouter(prefix="/auctions", tags=["auctions"])


def _refresh_drive_times():
    """Background: a fresh session, since the request's is closed by now.
    Pickup instructions follow the drive times, because which sales are
    close enough to pick up from is what decides who gets asked."""
    from ..database import SessionLocal
    from ..services import pickup
    db = SessionLocal()
    try:
        drive.refresh(db)
    except Exception as exc:  # noqa: BLE001
        print(f"Drive times skipped: {exc}")
    try:
        pickup.refresh(db)
    except Exception as exc:  # noqa: BLE001
        print(f"Pickup info skipped: {exc}")
    finally:
        db.close()


@router.get("", response_model=List[schemas.AuctionOut])
def list_auctions(background: BackgroundTasks, include_closed: bool = False,
                  include_hidden: bool = False, db: Session = Depends(get_db)):
    """Open auctions (closed ones stay in the DB but drop off the list),
    each annotated with its gold-mine tally: how many enriched lots are
    GOLD MINEs and their summed potential profit."""
    from sqlalchemy import func, or_
    q = db.query(models.Auction)
    if not include_closed:
        # Hide closed auctions — unless you imported lots from them, in which
        # case the card has to stay or your items look orphaned.
        imported = (db.query(models.Lot.auction_id)
                      .filter(models.Lot.auction_id.isnot(None))
                      .distinct())
        q = q.filter(or_(open_state.still_open(datetime.now()),
                         models.Auction.id.in_(imported)))
    if not include_hidden:
        # Dismissed auctions stay out unless you ask for them — except ones
        # you've imported lots from, where the card has to stay or the items
        # look orphaned.
        imported_ids = (db.query(models.Lot.auction_id)
                          .filter(models.Lot.auction_id.isnot(None)).distinct())
        q = q.filter(or_(models.Auction.hidden.is_(False),
                         models.Auction.hidden.is_(None),
                         models.Auction.id.in_(imported_ids)))
        # Forgotten sales are out unconditionally — "never see it again" beats
        # the imported-lots carve-out above, and the lots themselves keep
        # their auction name either way (routers/lots.py reads it per lot).
        forgotten = dismissed.ids(db)
        if forgotten:
            q = q.filter(or_(models.Auction.hibid_id.is_(None),
                             models.Auction.hibid_id.notin_(forgotten)))
    # Retired Vinted watches and closets never list, imported lots or not.
    q = q.filter(or_(models.Auction.external_id.is_(None),
                     ~models.Auction.external_id.like("vt-%")),
                 or_(models.Auction.auctioneer.is_(None),
                     models.Auction.auctioneer != "Vinted"))
    auctions = q.order_by(models.Auction.closing_date).all()
    # Watched auction houses first, each group still soonest-closing first.
    # A house you've starred is one you already trust, so its sales are worth
    # seeing before a stranger's that happens to close an hour earlier.
    starred = favorites.ids(db)
    auctions.sort(key=lambda a: (
        a.auctioneer_id not in starred,
        a.closing_date or datetime.max,
    ))
    # Drive times for auctions not yet measured - after the response, so
    # the list never waits on HiBid or OpenRouteService. The next load
    # shows them. Nothing to do when no drive-from address is saved.
    if drive.origin():
        background.add_task(_refresh_drive_times)
    return _attach_stats(db, auctions)


@router.get("/favorites")
def list_favorites(db: Session = Depends(get_db)):
    """Auction houses pinned to the top of the list."""
    rows = (db.query(models.FavoriteAuctioneer)
              .order_by(models.FavoriteAuctioneer.name).all())
    return [{"auctioneer_id": r.auctioneer_id, "name": r.name} for r in rows]


@router.post("/favorites", status_code=201)
def add_favorite(payload: dict, db: Session = Depends(get_db)):
    """Favourite an auction house.

    Takes whatever's to hand: a pasted company URL
    ("https://hibid.com/company/149798/budget-barn"), a bare id, or an
    auction_id already in the database.
    """
    company_id = favorites.parse_company_id(payload.get("company") or
                                            payload.get("auctioneer_id") or "")
    name = payload.get("name")
    if company_id is None and payload.get("auction_id"):
        auction = (db.query(models.Auction)
                     .filter(models.Auction.id == payload["auction_id"]).first())
        if auction and auction.auctioneer_id:
            company_id, name = auction.auctioneer_id, auction.auctioneer
    if company_id is None:
        raise HTTPException(
            status_code=422,
            detail="Need a HiBid company URL, a company id, or an auction_id "
                   "whose auctioneer is known")
    row = favorites.add(db, company_id, name)
    return {"auctioneer_id": row.auctioneer_id, "name": row.name}


@router.delete("/favorites/{company_id}")
def remove_favorite(company_id: int, db: Session = Depends(get_db)):
    return {"removed": favorites.remove(db, company_id)}


def _attach_stats(db: Session, auctions: list) -> list:
    """Annotate auction rows with gold-mine tallies and pipeline counts.

    Every endpoint that returns AuctionOut rows must go through here — a
    response with the schema's default zeros reads as "Not imported yet"
    in the UI even when the auction has a thousand lots in the database.
    """
    from sqlalchemy import case, func
    gold = dict()
    rows = (
        db.query(models.Lot.auction_id, func.count(models.Enrichment.id),
                 func.coalesce(func.sum(models.Enrichment.profit), 0))
        .join(models.Enrichment, models.Enrichment.lot_id == models.Lot.id)
        .filter(models.Enrichment.roi_status == "GOLD MINE")
        .group_by(models.Lot.auction_id)
        .all()
    )
    for auction_id, count, profit in rows:
        gold[auction_id] = (count, profit)

    # Per-auction pipeline state, so a card can say what's actually in the DB.
    stat_rows = (
        db.query(
            models.Lot.auction_id,
            func.count(models.Lot.id),
            func.count(case((models.Enrichment.status == "success", 1))),
            func.count(case((models.Enrichment.status.in_(["pending", "queued"]), 1))),
            func.count(case((models.Enrichment.status == "failed", 1))),
            func.count(case((models.Enrichment.ai_source == "vision-itemized", 1))),
            func.count(case(((models.Lot.logistics_ease == "HARD")
                             & models.Enrichment.status.in_(["pending", "failed"]), 1))),
            # What the auction's "Price N" (comps) button would look up:
            # no value yet, not hidden, not an unreachable pickup lot.
            func.count(case((models.Enrichment.est_resale.is_(None)
                             & models.Enrichment.status.in_(["pending", "failed"])
                             & models.Lot.hidden.isnot(True)
                             & models.Lot.unreachable_pickup.isnot(True), 1))),
        )
        .outerjoin(models.Enrichment, models.Enrichment.lot_id == models.Lot.id)
        .group_by(models.Lot.auction_id)
        .all()
    )
    stats = {r[0]: r[1:] for r in stat_rows}

    starred = favorites.ids(db)
    from ..services import calibration
    house_ratios = calibration.ratios(db)
    from ..services import auction_progress
    progress = auction_progress.counts(db)
    for a in auctions:
        a.gold_count, a.gold_profit = gold.get(a.id, (0, 0))
        at = progress.get(a.id)
        a.lots_open, a.lots_priced = (at["open"], at["priced"]) if at else (0, 0)
        (a.lots_imported, a.lots_enriched, a.lots_pending,
         a.lots_failed, a.lots_inspected,
         a.lots_hard_pending, a.lots_unpriced) = stats.get(a.id, (0, 0, 0, 0, 0, 0, 0))
        a.favorite = a.auctioneer_id in starred
        # This house's estimate-to-hammer track record, from its own closed
        # lots — how much to discount everything it claims.
        cal = house_ratios.get(a.auctioneer_id)
        a.estimate_ratio = cal["ratio"] if cal else None
        a.estimate_ratio_n = cal["n"] if cal else 0
    return auctions


def purge_stale_auctions(db: Session) -> int:
    """Delete closed auctions we never imported any lots from.

    Every scan appends whatever HiBid returns, so the table grows without
    bound. An auction that has closed AND has no lots holds nothing worth
    keeping — no enrichment, no corrections, no history. Auctions with lots
    are always kept, closed or not.
    """
    stale_ids = [
        row[0] for row in
        db.query(models.Auction.id)
          .outerjoin(models.Lot, models.Lot.auction_id == models.Auction.id)
          .filter(models.Auction.closing_date.isnot(None),
                  models.Auction.closing_date < datetime.now(),
                  models.Lot.id.is_(None))
          .all()
    ]
    if stale_ids:
        (db.query(models.Auction)
           .filter(models.Auction.id.in_(stale_ids))
           .delete(synchronize_session=False))
        db.commit()
    return len(stale_ids)


@router.post("/purge-stale")
def purge_stale(db: Session = Depends(get_db)):
    """Manually drop closed auctions with no imported lots."""
    return {"removed": purge_stale_auctions(db)}


@router.post("/analyze-shipping", status_code=202)
async def analyze_shipping(dry_run: bool = False,
                           force: bool = False,
                           db: Session = Depends(get_db)):
    """AI-read each open auction's shipping info + terms and store a rough
    per-item shipping cost estimate (see workers.enrich.run_ship_analysis).

    dry_run=true only counts, so the UI can put a real number and cost in
    its confirm dialog. force=true re-analyzes auctions already read.
    """
    q = (db.query(models.Auction)
           .filter(models.Auction.hibid_id.isnot(None))
           .filter(open_state.still_open(datetime.now())))
    if not force:
        # Never read: read it. A Canadian house read before the border
        # question existed, or whose terms left it open: ask again.
        q = q.filter(or_(
            models.Auction.ship_analyzed_at.is_(None),
            and_(func.upper(models.Auction.state).in_(shipping.CANADIAN_PROVINCES),
                 models.Auction.ships_to_us.is_(None))))
    targets = q.all()
    if dry_run:
        return {"auctions": len(targets), "dry_run": True}
    if not targets:
        return {"auctions": 0, "queued": False}

    # Hand the worker ids only — it fetches the shipping/terms text itself,
    # which keeps this response instant and makes the run resumable (the id
    # list persists on the job row; texts would bloat it).
    jobs.enqueue("ship-analysis", "Reading shipping policies",
                 total=len(targets),
                 payload={"auction_ids": [a.id for a in targets]})
    return {"auctions": len(targets), "queued": True}


def _refresh_gold_bids(db: Session) -> dict:
    """Queue a targeted bid refresh of every open, visible gold mine."""
    from .lots import _auctions_behind
    now = datetime.now()
    lot_ids = [r[0] for r in (
        db.query(models.Lot.lot_id)
          .join(models.Enrichment, models.Enrichment.lot_id == models.Lot.id)
          .filter(models.Enrichment.roi_status == "GOLD MINE",
                  or_(models.Lot.hidden.is_(False), models.Lot.hidden.is_(None)),
                  or_(models.Lot.closes_at.is_(None), models.Lot.closes_at >= now),
                  or_(models.Lot.status.is_(None), ~models.Lot.status.like("CLOSED%")))
          .all())]
    if not lot_ids:
        return {"lots": 0, "auctions": 0, "queued": False,
                "reason": "no open gold mines to refresh"}
    info = _auctions_behind(db, lot_ids)
    if not info["auction_ids"]:
        return {"lots": len(lot_ids), "auctions": 0, "queued": False,
                "reason": "none of the gold mines are in an open HiBid sale"}
    # lot_ids makes the worker fetch these lots by number, not whole
    # catalogues (workers/refresh.run_bid_refresh).
    jobs.enqueue("bid-refresh", "Refreshing gold mine bids",
                 total=info["auctions"],
                 payload={"auction_ids": info["auction_ids"], "lot_ids": lot_ids})
    return {"lots": len(lot_ids), "auctions": info["auctions"], "queued": True}


@router.post("/refresh-bids", status_code=202)
def refresh_bids(window_hours: float | None = None, gold_only: bool = False,
                 db: Session = Depends(get_db)):
    """Re-pull current bids from HiBid and recompute ROI at the new bids.
    Free — no AI calls.

    Limited to auctions closing inside BID_REFRESH_WINDOW_HOURS, same as the
    hourly loop. Pass window_hours=0 to refresh everything still open.

    gold_only: just the open gold mines, fetched lot by lot rather than
    whole catalogues - the button's default (the user's call, 2026-11-27:
    "prioritize refreshing bids on the gold mines only"). They're the lots
    a bid decision rests on, and three catalogues of 2,800 lots to reach
    156 of them was the slow way.
    """
    if gold_only:
        return _refresh_gold_bids(db)
    from ..workers.refresh import auctions_due_for_bid_refresh
    ids = auctions_due_for_bid_refresh(db, window_hours)
    if not ids:
        return {"auctions": 0, "queued": False,
                "reason": "nothing closing inside the refresh window"}
    jobs.enqueue("bid-refresh", "Refreshing current bids",
                 total=len(ids), payload={"auction_ids": ids})
    return {"auctions": len(ids), "queued": True}


@router.get("/categories")
async def list_categories():
    """HiBid's top-level category tree, for the scan filter dropdown."""
    return await hibid.fetch_categories()


@router.post("/scan", response_model=List[schemas.AuctionOut])
async def scan_auctions(payload: schemas.ScanRequest,
                        db: Session = Depends(get_db)):
    """Discover open auctions near the configured zip and store them."""
    # Keep the table from growing without bound — every scan appends.
    removed = purge_stale_auctions(db)
    if removed:
        print(f"Purged {removed} closed auctions with no imported lots")

    # A nationwide ("Anywhere") scan with no status limit would return every
    # open auction on HiBid — enforced here too, not just in the UI, so it
    # can't be bypassed by calling this endpoint directly.
    status = payload.status
    if payload.radius_miles == -1 and status not in ("CLOSING", "HOT"):
        status = "CLOSING"

    job = jobs.start("scan", "Scanning HiBid for auctions…")
    try:
        found = await hibid.discover_auctions(
            zip_code=payload.zip,
            radius_miles=payload.radius_miles,
            closing_within_days=payload.closing_within_days,
            include_nationwide=payload.include_nationwide,
            search_text=payload.search_text,
            category_id=payload.category_id,
            auction_type=payload.auction_type,
            status=status,
        )
    finally:
        jobs.finish(job)
    # Forgotten sales never make it into the table, so no later purge or
    # re-scan can resurrect them and nothing downstream has to re-filter.
    forgotten = dismissed.ids(db)
    skipped = sum(1 for a in found if a.get("hibid_id") in forgotten)
    if skipped:
        print(f"Skipped {skipped} forgotten auctions")
    stored = []
    for a in found:
        if a.get("hibid_id") in forgotten:
            continue
        row = db.query(models.Auction).filter(
            models.Auction.hibid_id == a["hibid_id"]).first()
        if row:
            # A sale that moved is measured again from the drive-from address.
            if (row.geo_lat, row.geo_lng) != (a.get("geo_lat"), a.get("geo_lng")):
                row.drive_minutes = None
                row.drive_from = None
            for k, v in a.items():
                setattr(row, k, v)
        else:
            row = models.Auction(**a)
            db.add(row)
        stored.append(row)
    db.commit()
    # Drive times for anything not yet measured from the saved address.
    # Off the event loop (it's a blocking HTTP call) and never fatal: a
    # missing key or quota leaves times blank and the scan result stands.
    try:
        import asyncio
        await asyncio.to_thread(drive.refresh, db)
    except Exception as exc:  # noqa: BLE001
        print(f"Drive times skipped: {exc}")

    # When scanning within a category and/or a keyword, annotate each
    # auction with how many of its lots actually match — so the UI can
    # offer "import just those" instead of the whole catalog.
    search_text = (payload.search_text or "").strip()
    if (payload.category_id and payload.category_id != -1) or search_text:
        cjob = jobs.start("scan", f"Counting matching lots in {len(stored)} auctions…",
                          total=len(stored))
        try:
            counts = await hibid.count_matching_lots(
                [r.hibid_id for r in stored if r.hibid_id], payload.category_id,
                search_text)
        finally:
            jobs.finish(cjob)
        for r in stored:
            r.category_lot_count = counts.get(r.hibid_id)
            r.category_count_for = payload.category_id
            r.category_count_search = search_text or None
        db.commit()   # persist so a page refresh keeps the "Import N" button
    # Auto-analyze shipping for auctions the user can't drive to: anything a
    # non-local scan surfaced would have to ship, so its terms are worth an
    # AI read up front. ship_analyzed_at gates it — an auction is only ever
    # paid for once, no matter how many scans re-surface it.
    to_analyze = [r.id for r in stored
                  if r.source == "Ship"
                  and (r.ship_analyzed_at is None
                       # A Canadian house whose terms never settled the
                       # border question is asked again - cents per scan,
                       # against lots that could never arrive.
                       or (shipping.is_canadian(r.state) and r.ships_to_us is None))]
    if to_analyze:
        jobs.enqueue("ship-analysis", "Reading shipping policies",
                     total=len(to_analyze), payload={"auction_ids": to_analyze})

    # Attach the same stats GET /auctions serves — without this, previously
    # imported auctions come back with zeroed counts and the UI shows them
    # as "Not imported yet" until the next idle refresh.
    return _attach_stats(db, stored)


@router.post("/{auction_id}/import", status_code=202)
def import_lots(auction_id: int, category_id: int = -1,
                bolo_only: bool = False, search_text: str = "",
                db: Session = Depends(get_db)):
    """Queue one auction's lot import on the worker (idempotent upsert).
    category_id and/or search_text limit the import to a HiBid category
    and/or a keyword, applied server-side by the same lot search the scan
    used to count matches.

    This used to fetch and save inline, holding the HTTP request open while
    HiBid paged through the catalog — fine at 80 lots, a timeout at 1,200,
    and closing the tab cancelled the request coroutine and the import with
    it. The worker's bulk path is resumable, survives deploys, and fetches
    the same premium metadata; a single auction is simply a bulk of one.
    """
    auction = db.query(models.Auction).filter(models.Auction.id == auction_id).first()
    if not auction or not auction.hibid_id:
        raise HTTPException(status_code=404, detail="Auction not found")
    # No refusal here: this queues behind whatever import-all is already
    # running (the worker serialises heavy jobs itself, in order) instead
    # of making the user re-click once the first one finishes.
    jobs.enqueue("import-all", f"Importing lots from {auction.name}",
                 total=1,
                 payload={"auction_ids": [auction_id],
                          "category_id": category_id,
                          "bolo_only": bolo_only,
                          "search_text": search_text})
    return {"auction_id": auction_id, "queued": True}


@router.post("/import-all", status_code=202)
def import_all(payload: schemas.ImportAllRequest, db: Session = Depends(get_db)):
    """Import lots from MANY auctions as one background job — the "scan found
    20 auctions with a few antiques each" case. category_id and/or
    search_text limit every import to a HiBid category and/or a keyword —
    the same filters the scan counted matches with. The caller sends the
    auctions in display order and leaves out ones it knows have no
    matching lots."""
    known = {a.id for a in
             db.query(models.Auction.id)
               .filter(models.Auction.id.in_(payload.auction_ids),
                       models.Auction.hibid_id.isnot(None))
               .all()}
    ids = [aid for aid in payload.auction_ids if aid in known]
    if not ids:
        return {"auctions": 0, "queued": False}
    jobs.enqueue("import-all", f"Importing lots from {len(ids)} auctions",
                 total=len(ids),
                 payload={"auction_ids": ids,
                          "category_id": payload.category_id,
                          "bolo_only": payload.bolo_only,
                          "search_text": payload.search_text})
    return {"auctions": len(ids), "queued": True}


@router.post("/backfill-photos", status_code=202)
def backfill_photos(db: Session = Depends(get_db)):
    """Fill in the photo list on the lots already on file.

    The photo list only started being kept on 2026-09-25; a lot imported
    before that has a photo count and no list, so the AI is shown one
    thumbnail of a lot that has five photos. Re-importing would fix them and
    also pull in every lot the original import filtered out - thousands of
    rows nobody asked for - so this writes photos and nothing else.

    Only auctions with lots on file are queued: there is nothing to fill in
    for the rest, and fetching them would be a long job doing no work.
    """
    if jobs.has_pending("backfill-photos"):
        return {"auctions": 0, "queued": False, "already_running": True}
    ids = [r[0] for r in
           db.query(models.Auction.id)
             .join(models.Lot, models.Lot.auction_id == models.Auction.id)
             .filter(models.Auction.hibid_id.isnot(None))
             .group_by(models.Auction.id)
             .order_by(models.Auction.id)
             .all()]
    if not ids:
        return {"auctions": 0, "queued": False}
    jobs.enqueue("backfill-photos", f"Filling in photos for {len(ids)} auctions",
                 total=len(ids), payload={"auction_ids": ids})
    return {"auctions": len(ids), "queued": True}


@router.post("/{auction_id}/live", response_model=schemas.AuctionOut)
def set_auction_live(auction_id: int, live: bool = True,
                     db: Session = Depends(get_db)):
    """Switch Live Auction mode on or off (workers/live): bids refresh every
    minute. An
    auction whose last lot has closed can't be switched on."""
    auction = (db.query(models.Auction)
                 .filter(models.Auction.id == auction_id).first())
    if not auction:
        raise HTTPException(status_code=404, detail="Auction not found")
    if live:
        if not auction.hibid_id:
            raise HTTPException(status_code=422,
                                detail="Live mode reads bids from HiBid; this auction isn't a HiBid sale.")
        still = (db.query(models.Auction)
                   .filter(models.Auction.id == auction_id,
                           open_state.still_open(datetime.utcnow()))
                   .count())
        if not still:
            raise HTTPException(status_code=422, detail="This auction has closed.")
    auction.live = live
    # A hand switch is the user's say: on clears any opt-out; off opts this
    # auction out of the hour-to-close rule, or it would flip back on within
    # a minute (workers/live.auto_start).
    auction.live_auto = False
    auction.live_opt_out = not live
    db.commit()
    db.refresh(auction)
    return _attach_stats(db, [auction])[0]


@router.post("/{auction_id}/hide", response_model=schemas.AuctionOut)
def set_auction_hidden(auction_id: int, hidden: bool = True,
                       db: Session = Depends(get_db)):
    """Forget an auction you're not interested in (or bring it back).

    Scans keep re-surfacing the same sales, so a judgement made once should
    stick — permanently. The dismissal is recorded against the HiBid event id
    (services/dismissed.py) as well as the row, because the row itself can be
    purged once the sale closes; without the durable record, a re-scan brought
    dismissed auctions back. Any lots already imported stay put.
    """
    auction = (db.query(models.Auction)
                 .filter(models.Auction.id == auction_id).first())
    if not auction:
        raise HTTPException(status_code=404, detail="Auction not found")
    auction.hidden = hidden
    db.commit()
    if auction.hibid_id:
        if hidden:
            dismissed.add(db, auction.hibid_id, auction.name)
        else:
            dismissed.remove(db, auction.hibid_id)
    db.refresh(auction)
    return _attach_stats(db, [auction])[0]


@router.get("/dismissed")
def list_dismissed(db: Session = Depends(get_db)):
    """Auctions the user has forgotten, newest first — powers the restore
    list, which is the only way back once a sale is skipped at scan time."""
    return [{"hibid_id": r.hibid_id, "name": r.name, "created_at": r.created_at}
            for r in dismissed.listed(db)]


@router.delete("/dismissed/{hibid_id}")
def undismiss(hibid_id: int, db: Session = Depends(get_db)):
    """Un-forget one auction. It reappears on the next scan that finds it;
    any row still on file is un-hidden immediately."""
    restored = dismissed.remove(db, hibid_id)
    (db.query(models.Auction)
       .filter(models.Auction.hibid_id == hibid_id)
       .update({"hidden": False}, synchronize_session=False))
    db.commit()
    return {"restored": restored}


@router.post("/{auction_id}/enrich-all", status_code=202)
def enrich_all(auction_id: int, skip_hard: bool = False, db: Session = Depends(get_db)):
    """Queue enrichment for every pending/failed lot in an auction. Safe to
    re-run — already-successful lots are skipped. skip_hard leaves out
    HARD-to-ship lots, which rarely clear the ROI bar and cost the same to
    enrich as anything else."""
    from .enrichment import _can_be_gold, _worth_pricing
    q = (db.query(models.Lot).join(models.Enrichment)
           .filter(models.Lot.auction_id == auction_id,
                   _worth_pricing(),
                   models.Enrichment.status.in_(["pending", "failed"])))
    if skip_hard:
        q = q.filter(models.Lot.logistics_ease != "HARD")
    lot_ids, skipped = _can_be_gold(db, [lot.id for lot in q.all()])
    if not lot_ids:
        return {"auction_id": auction_id, "queued": 0, "skipped_wont_be_gold": skipped}
    db.query(models.Enrichment).filter(
        models.Enrichment.lot_id.in_(lot_ids)
    ).update({"status": "queued", "queued_task": "enrich",
              "queued_at": datetime.now(timezone.utc),
              "queue_rank": 0, "claimed_at": None},
             synchronize_session=False)
    db.commit()
    return {"auction_id": auction_id, "queued": len(lot_ids), "skipped_wont_be_gold": skipped}


@router.delete("/{auction_id}")
def delete_auction(auction_id: int, dry_run: bool = False, force: bool = False,
                   db: Session = Depends(get_db)):
    """Delete one auction and everything imported from it. Permanent.

    Hiding an auction takes it out of the views and is what you want almost
    always. This is for a sale that should not be on the machine at all -
    the case that prompted it was dropping the two government sources, whose
    scrapers were removed, leaving rows nothing could ever refresh again.

    Deletion order matches the closed-lot flush: there is no delete-cascade
    on the models, so the price trail and the enrichments go before the lots
    that own them, or the foreign key rolls the whole thing back.

    A watched lot blocks the delete unless force=true. Watching is the one
    signal the user has given about a specific lot, and taking it out from
    under them silently is worse than making them ask twice.
    """
    auction = db.query(models.Auction).filter(models.Auction.id == auction_id).first()
    if not auction:
        raise HTTPException(status_code=404, detail="No such auction")
    lots = db.query(models.Lot).filter(models.Lot.auction_id == auction_id).all()
    watched = [l for l in lots if l.watched]
    info = {"auction_id": auction_id, "name": auction.name,
            "lots": len(lots), "watched": len(watched)}
    if dry_run:
        return {**info, "dry_run": True, "deleted": False}
    if watched and not force:
        raise HTTPException(
            status_code=409,
            detail=(f"{len(watched)} lot(s) here are on your watch list. "
                    f"Pass force=true to delete them anyway."))
    ids = [l.id for l in lots]
    lot_keys = [l.lot_id for l in lots]
    if ids:
        (db.query(models.PriceObservation)
           .filter(models.PriceObservation.lot_id.in_(ids))
           .delete(synchronize_session=False))
        (db.query(models.Enrichment)
           .filter(models.Enrichment.lot_id.in_(ids))
           .delete(synchronize_session=False))
        (db.query(models.Lot)
           .filter(models.Lot.id.in_(ids))
           .delete(synchronize_session=False))
    if lot_keys:
        # The hide memory is keyed by the lot's external id and outlives the
        # row on purpose, so that a re-import cannot resurrect a hidden lot.
        # Nothing can re-import these, so the entries are just litter.
        (db.query(models.HiddenLot)
           .filter(models.HiddenLot.lot_id.in_(lot_keys))
           .delete(synchronize_session=False))
    db.query(models.Auction).filter(models.Auction.id == auction_id).delete(
        synchronize_session=False)
    db.commit()
    return {**info, "dry_run": False, "deleted": True}
