from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, Body, Depends, HTTPException, Query
from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

from .. import models, schemas
from ..database import get_db
from ..services import jobs
from ..workers.enrich import _apply_roi, ai_done, ai_done_sql
from ..services import ai_queue, closing_order, open_state
from ..services.spend_scope import _can_be_gold, _not_hidden, _worth_pricing  # noqa: F401

router = APIRouter(prefix="/lots", tags=["enrichment"])


def _refuse_if_locked(lot: models.Lot) -> None:
    """A lot AI has already priced is locked against another paid run."""
    if ai_done(lot.enrichment):
        raise HTTPException(status_code=409,
                            detail="Already priced by AI - locked so it isn't paid for twice")


@router.post("/{lot_id}/comps", status_code=202)
def comps_lot(lot_id: str, db: Session = Depends(get_db)):
    """Price one lot from sold comps on its own title - no AI. Queued for
    the worker like the AI tasks, so it runs even while a bulk re-price
    job has the re-price slot."""
    lot = db.query(models.Lot).filter(models.Lot.lot_id == lot_id).first()
    if not lot:
        raise HTTPException(status_code=404, detail="Lot not found")
    _refuse_if_locked(lot)
    e = lot.enrichment
    if e.status == "queued":
        return {"lot_id": lot_id, "status": "queued"}
    e.status = "queued"
    e.queued_task = "comps"
    e.queued_at = datetime.now(timezone.utc)
    e.queue_rank = 0
    e.claimed_at = None
    db.commit()
    return {"lot_id": lot_id, "status": "queued"}


@router.post("/{lot_id}/enrich", status_code=202)
def enrich_lot(lot_id: str, db: Session = Depends(get_db)):
    lot = db.query(models.Lot).filter(models.Lot.lot_id == lot_id).first()
    if not lot:
        raise HTTPException(status_code=404, detail="Lot not found")
    _refuse_if_locked(lot)

    lot.enrichment.status = "queued"
    lot.enrichment.queued_task = "enrich"
    lot.enrichment.queued_at = datetime.now(timezone.utc)
    lot.enrichment.queue_rank = 0
    lot.enrichment.claimed_at = None
    # The user asked for a fresh look at THIS lot, and a fresh look includes
    # a fresh audit. A lot with any verdict is never re-audited, and the
    # verdict only clears when the value changes - so a LeBron rookie whose
    # re-price came back at the same $56 kept an audit verdict produced
    # under the old rules, with no way to shake it. Bulk paths leave
    # verdicts alone; one click on one lot is a different intent.
    lot.enrichment.gold_check = None
    lot.enrichment.gold_check_note = None
    db.commit()

    # Returns immediately: the worker process picks this up within a poll.
    # Nothing here blocks on the AI call — that was the Streamlit failure mode,
    # and running it in the API process was the one after that.
    return {"lot_id": lot_id, "status": "queued"}


@router.post("/enrich-batch", status_code=202)
def enrich_batch(payload: schemas.EnrichBatchRequest, db: Session = Depends(get_db)):
    """Queue enrichment for an explicit, ordered list of lots — the frontend
    sends what's visible on screen, top row first, so the user's current view
    gets processed before anything else. Already-successful lots are skipped.

    One light SELECT plus batched UPDATEs, not ORM objects: the old per-lot
    loop lazy-loaded each enrichment (two queries a lot), so queueing an
    800-lot "Enrich all" took long enough to read as the button doing
    nothing at all."""
    ids = _db_ids(db, payload.lot_ids)
    if not payload.in_page_order:
        ids = closing_order.by_db_id(db, ids)
    queued, skipped = ai_queue.queue(db, ids)
    db.commit()
    return {"queued": len(queued), "skipped_wont_be_gold": skipped}


def _db_ids(db: Session, lot_ids: list[str]) -> list[int]:
    """Database ids for the page's lot ids, in the order given."""
    ids = dict(db.query(models.Lot.lot_id, models.Lot.id)
                 .filter(models.Lot.lot_id.in_(lot_ids)).all())
    return [ids[i] for i in dict.fromkeys(lot_ids) if i in ids]


@router.post("/price-and-inspect", status_code=202)
def price_and_inspect(payload: schemas.PriceAndInspectRequest, db: Session = Depends(get_db)):
    """One press for a whole auction: look up sold comps for the lots with
    no value, then AI-inspect everything that has one.

    The lots priced already go to the AI queue now. The rest are inspected
    by the re-price job itself when it ends (workers/enrich._inspect_priced),
    so the second step happens with the tab closed and survives a deploy.

    What each lot needs is decided here, not by the page: its rows can be
    minutes old, and a lot priced since must not be looked up again."""
    ids = _db_ids(db, payload.lot_ids)
    rows = (db.query(models.Lot.id, models.Enrichment.est_resale)
              .join(models.Enrichment)
              .filter(models.Lot.id.in_(ids), _worth_pricing(), ~ai_done_sql(),
                      models.Enrichment.status != "queued").all())
    value = dict(rows)
    ordered = [i for i in ids if i in value]
    to_price, skipped = _can_be_gold(db, [i for i in ordered if value[i] is None])
    queued, skipped_ai = ai_queue.queue(db, [i for i in ordered if value[i] is not None])
    db.commit()
    job_id = None
    if to_price:
        job_id = jobs.enqueue(
            "reprice", "Pricing lots, then AI-inspecting them", total=len(to_price),
            payload={"lot_ids": to_price, "then_inspect": True,
                     "auctions": _auctions_of(db, to_price)})
    return {"pricing": len(to_price), "inspecting": len(queued), "job_id": job_id,
            "skipped_wont_be_gold": skipped + skipped_ai}


def _auctions_of(db: Session, lot_db_ids: list[int]) -> list[int]:
    """Whose lots a job covers, so each auction's header can show its own
    progress (services/auction_progress)."""
    return sorted(r[0] for r in db.query(models.Lot.auction_id)
                  .filter(models.Lot.id.in_(lot_db_ids),
                          models.Lot.auction_id.isnot(None)).distinct())


@router.post("/stop-run")
def stop_run(payload: schemas.StopRunRequest, db: Session = Depends(get_db)):
    """Stop one run and leave everything else in the queue alone. Finished
    work is kept, and a lot being worked right now finishes: stopping it
    halfway would pay for the AI call and save nothing.

    The job goes first. It queues its inspections while holding its own row
    (see _inspect_priced), so by the time the lots are taken off the queue
    here, either they are already on it or they never will be."""
    stopped = 0
    if payload.auction_id is not None:
        # Only a job that is this auction's alone. One covering several is
        # stopped from the status bar, where it says so.
        for j in jobs.active():
            if j.get("auctions") == [payload.auction_id] and not j["cancelled"]:
                stopped += bool(jobs.cancel(j["id"]))
    if payload.job_id:
        stopped += bool(jobs.cancel(payload.job_id))
    lots = 0
    if payload.auction_id is not None or payload.lot_ids:
        scope = db.query(models.Lot.id)
        scope = (scope.filter(models.Lot.auction_id == payload.auction_id)
                 if payload.auction_id is not None
                 else scope.filter(models.Lot.lot_id.in_(payload.lot_ids)))
        lots = ai_queue.unqueue(db, scope)
        db.commit()
    return {"jobs_stopped": stopped, "lots_unqueued": lots}


@router.post("/reprice", status_code=202)
def reprice(auction_id: int | None = None, weak_only: bool = False,
            unpriced_only: bool = False, dry_run: bool = False,
            auction_ids: list[int] | None = Query(None),
            category: str | None = None,
            max_next_bid: float | None = Query(None, gt=0, description="leave out lots that cost more than this to bid on"),
            closes_within_hours: float | None = Query(None, gt=0, le=8760, description="only lots closing within this long"),
            payload: schemas.RepriceRequest | None = Body(None),
            db: Session = Depends(get_db)):
    """Recompute comps + ROI for enriched lots using current pricing rules.

    Reuses the AI title and verdict already stored, so it's the right way to
    apply a pricing change to old data. Near-free: the only model spend is
    the second-opinion audit on lots that come out GOLD MINE (~half a cent
    each, see workers/enrich._verify_gold).

    weak_only limits it to lots priced from asking listings - the ones an
    outage or a bad query left behind - and first purges every cached EMPTY
    sold answer, because otherwise the re-price is handed the same empties
    back for a week and changes nothing. dry_run reports both counts and
    spends nothing, so the request cost is known before it is paid.
    """
    from ..services import pricing
    q = (db.query(models.Lot.id, models.Lot.lot_id)
           .join(models.Enrichment)
           .filter(_worth_pricing(),
                   # AI-priced lots are locked: never searched again.
                   ~ai_done_sql()))
    if unpriced_only:
        # Never-priced lots, searched on their raw auction titles: the
        # comps-only first pass. No AI spend - the worker falls back to
        # lot.title when there is no enriched one - so the only cost is one
        # SoldComps request per lot. Open auctions only; a price on a closed
        # lot buys nothing. The status stays pending, so the AI pass still
        # knows these lots are owed a condition judgement.
        q = (q.join(models.Auction, models.Lot.auction_id == models.Auction.id)
               .filter(models.Enrichment.est_resale.is_(None),
                       open_state.still_open(datetime.now())))
    elif payload and payload.lot_ids:
        # An explicit selection: the user ticked these. No scope filter -
        # a lot with no AI title is searched on its raw one, a lot with a
        # value already is searched again. Their intent, their request cost.
        q = q.filter(models.Lot.lot_id.in_(payload.lot_ids))
    else:
        q = q.filter(models.Enrichment.enriched_title.isnot(None))
    if auction_id:
        q = q.filter(models.Lot.auction_id == auction_id)
    # The on-screen scope. A production dry run of the comps-only pass came
    # back with 8,262 lots when the user was thinking of about 2,000: the
    # whole inventory, not the auctions and category they had in view. The
    # button now sends what the screen shows, so the request count quoted
    # is the one they meant.
    if auction_ids:
        q = q.filter(models.Lot.auction_id.in_(auction_ids))
    if category:
        q = q.filter(models.Lot.category == category)
    if max_next_bid is not None:
        # The user's bid limit: a lot they will never bid on isn't worth a
        # comp lookup. No bid on file counts as under it.
        q = q.filter(func.greatest(func.coalesce(models.Lot.next_bid, 0),
                                   func.coalesce(models.Lot.current_bid, 0)) <= max_next_bid)
    if closes_within_hours is not None:
        # The inventory's "Closes" dropdown. No closing time isn't soon.
        now = datetime.now()
        q = q.filter(models.Lot.closes_at >= now,
                     models.Lot.closes_at <= now + timedelta(hours=closes_within_hours))
    if weak_only:
        q = q.filter(models.Enrichment.price_source.ilike("active%"))
    rows = q.all()
    if payload and payload.in_page_order and payload.lot_ids:
        # The page's order, top row first, so lots price as the user reads.
        at = {lot_id: i for i, lot_id in enumerate(payload.lot_ids)}
        rows.sort(key=lambda r: at.get(r[1], len(at)))
        lot_ids = [r[0] for r in rows]
    else:
        # Soonest-closing first. run_reprice only sorts a run it starts
        # itself; a queued job resumes from this list as given, so before
        # this the queued path ran in whatever order the database returned.
        lot_ids = closing_order.by_db_id(db, [r[0] for r in rows])
    lot_ids, skipped = _can_be_gold(db, lot_ids)
    if dry_run:
        return {"repricing": len(lot_ids), "dry_run": True,
                "skipped_wont_be_gold": skipped,
                "cache_empties": pricing.count_empty_sold_cache() if weak_only else 0,
                # About one request per lot: the first query variant answers
                # nearly every time, and the durable cache absorbs repeats.
                "requests_estimate": len(lot_ids) if unpriced_only else None}
    if not lot_ids:
        return {"repricing": 0, "skipped_wont_be_gold": skipped}
    # No refusal: a second reprice queues behind the first rather than
    # being refused outright — the worker runs heavy jobs one at a time
    # itself, in order, so this just waits its turn.
    # Purge BEFORE enqueueing, so the worker never sees the stale empties.
    purged = pricing.purge_empty_sold_cache() if weak_only else 0
    job_id = jobs.enqueue("reprice", "Re-pricing lots with current comp rules",
                          total=len(lot_ids),
                          payload={"lot_ids": lot_ids, "auctions": _auctions_of(db, lot_ids)})
    return {"repricing": len(lot_ids), "cache_purged": purged, "job_id": job_id,
            "skipped_wont_be_gold": skipped}


@router.post("/audit-golds", status_code=202)
def audit_golds(db: Session = Depends(get_db)):
    """Queue the second-opinion audit for every GOLD MINE the checker never
    saw — and for every thin-evidence lot with enough profit on the table
    to be worth promoting (see workers/enrich.run_audit_sweep, whose
    filters this count must mirror or the job never enqueues for them).
    Costs ~half a cent per lot, nothing when none need it."""
    from ..workers.enrich import PROMOTE_MIN_PROFIT
    n = (db.query(models.Lot.id)
           .join(models.Enrichment, models.Enrichment.lot_id == models.Lot.id)
           .join(models.Auction, models.Lot.auction_id == models.Auction.id)
           .filter(models.Enrichment.gold_check.is_(None),
                   _worth_pricing(),
                   open_state.still_open(datetime.now()),
                   (models.Enrichment.roi_status == "GOLD MINE")
                   | ((models.Enrichment.roi_status == "PASS")
                      & models.Enrichment.roi_reason.like("only %")
                      & (models.Enrichment.profit >= PROMOTE_MIN_PROFIT)))
           .count())
    if not n:
        return {"auditing": 0}
    jobs.enqueue("audit-golds", "Auditing unchecked golds", total=n)
    return {"auditing": n}


@router.post("/str-golds", status_code=202)
def str_golds(db: Session = Depends(get_db)):
    """Queue a sell-through check for every open gold mine with no STR, or
    one over a week old. Two SoldComps requests per lot; nothing when none
    are due. Regrades and bid refreshes queue this themselves."""
    from ..workers.enrich import queue_str_sweep
    return {"checking": queue_str_sweep(db)}


@router.post("/photo-golds", status_code=202)
def photo_golds(db: Session = Depends(get_db)):
    """Queue the photo check for every open gold mine that has sold photos
    and no check yet. About a cent a lot; nothing when none are due.
    Re-prices, regrades and bid refreshes queue this themselves."""
    from ..workers.enrich import queue_photo_sweep
    return {"checking": queue_photo_sweep(db)}


@router.post("/match-twins")
def match_twins(dry_run: bool = True,
                auction_id: list[int] | None = Query(None, description="limit to these auctions"),
                db: Session = Depends(get_db)):
    """Make every group of same-title lots carry one value - the most
    recently priced lot's. Free: nothing is looked up, values are copied.
    A dry run (the default) only counts what would change."""
    from ..workers.enrich import match_twins as _match
    return _match(db, dry_run=dry_run, auction_ids=auction_id)


@router.post("/enrich-category", status_code=202)
def enrich_category(category: str, skip_hard: bool = False, dry_run: bool = False,
                    db: Session = Depends(get_db)):
    """Queue enrichment for every pending/failed lot in one category, across
    ALL imported auctions — but only open ones: pricing a lot you can no
    longer bid on spends money on nothing. Same contract as an auction's
    enrich-all: already-successful lots are skipped, skip_hard leaves out
    HARD-to-ship lots, dry_run only counts so the UI can show cost first."""
    q = (db.query(models.Lot.id).join(models.Enrichment)
           .join(models.Auction, models.Lot.auction_id == models.Auction.id)
           .filter(models.Lot.category == category,
                   _worth_pricing(),
                   models.Enrichment.status.in_(["pending", "failed"]),
                   open_state.still_open(datetime.now())))
    if skip_hard:
        q = q.filter(models.Lot.logistics_ease != "HARD")
    lot_ids, skipped = _can_be_gold(db, [row[0] for row in q.all()])
    if dry_run:
        return {"category": category, "lots": len(lot_ids), "dry_run": True,
                "skipped_wont_be_gold": skipped}
    if not lot_ids:
        return {"category": category, "queued": 0, "skipped_wont_be_gold": skipped}
    db.query(models.Enrichment).filter(
        models.Enrichment.lot_id.in_(lot_ids)
    ).update({"status": "queued", "queued_task": "enrich",
              "queued_at": datetime.now(timezone.utc),
              "queue_rank": 0, "claimed_at": None},
             synchronize_session=False)
    db.commit()
    return {"category": category, "queued": len(lot_ids), "skipped_wont_be_gold": skipped}


@router.post("/re-enrich-blind", status_code=202)
def re_enrich_blind(auction_id: int | None = None, dry_run: bool = False,
                    db: Session = Depends(get_db)):
    """Re-queue lots that were 'enriched' while the AI was unreachable.

    A dead API key doesn't fail a lot — the AI pass just silently returns
    nothing, comps run against the raw auction title, and the lot lands on
    'success' with no identification and no condition verdict (the 2026-09-19
    key outage produced 171 of these). Blind = success, no ai_source, no
    enriched title, and no retail-in-title price standing in. Re-queueing
    sends them through the full pipeline again."""
    q = (db.query(models.Lot.id).join(models.Enrichment)
           .filter(models.Enrichment.status == "success",
                   _worth_pricing(),
                   or_(models.Enrichment.ai_source.is_(None),
                       models.Enrichment.ai_source == "none"),
                   models.Enrichment.enriched_title.is_(None),
                   or_(models.Enrichment.price_source.is_(None),
                       ~models.Enrichment.price_source.like("retail $%"))))
    if auction_id:
        q = q.filter(models.Lot.auction_id == auction_id)
    lot_ids = [row[0] for row in q.all()]
    if dry_run:
        return {"lots": len(lot_ids), "dry_run": True}
    if not lot_ids:
        return {"queued": 0}
    db.query(models.Enrichment).filter(
        models.Enrichment.lot_id.in_(lot_ids)
    ).update({"status": "queued", "queued_task": "enrich",
              "queued_at": datetime.now(timezone.utc),
              "queue_rank": 0, "claimed_at": None},
             synchronize_session=False)
    db.commit()
    return {"queued": len(lot_ids)}


@router.post("/reinspect-no-comps", status_code=202)
def reinspect_no_comps(dry_run: bool = False,
                       db: Session = Depends(get_db)):
    """Re-run itemized inspection on every enriched lot that still has no
    usable price (est_resale is NULL) — the inspect strategy now falls back
    to the AI's own value estimate, so a re-run can put numbers on these.
    Only open auctions (a price on a closed lot buys nothing) and only lots
    with an image. dry_run counts, so the caller can show cost first."""
    from datetime import datetime
    rows = (
        db.query(models.Lot).join(models.Enrichment)
        .join(models.Auction, models.Lot.auction_id == models.Auction.id)
        .filter(models.Enrichment.status != "queued",
                ~ai_done_sql(),         # AI-priced lots are locked
                _worth_pricing(),
                models.Enrichment.est_resale.is_(None),
                open_state.still_open(datetime.now()),
                (models.Lot.fullsize_url.isnot(None))
                | (models.Lot.thumbnail_url.isnot(None)))
        .all()
    )
    if dry_run:
        return {"lots": len(rows), "dry_run": True}
    queued_at = datetime.now(timezone.utc)
    rows.sort(key=lambda l: l.closes_at or datetime.max)   # soonest-closing first
    for rank, lot in enumerate(rows):
        lot.enrichment.status = "queued"
        lot.enrichment.queued_task = "inspect"
        lot.enrichment.queued_at = queued_at
        lot.enrichment.queue_rank = rank
        lot.enrichment.claimed_at = None
    db.commit()
    return {"queued": len(rows)}


@router.post("/{lot_id}/inspect", status_code=202)
def inspect_lot(lot_id: str, db: Session = Depends(get_db)):
    """Itemized vision pass for mixed lots — identify and price each item in
    the photo individually. Costlier than /enrich (one comp lookup per item)."""
    lot = db.query(models.Lot).filter(models.Lot.lot_id == lot_id).first()
    if not lot:
        raise HTTPException(status_code=404, detail="Lot not found")
    if not (lot.thumbnail_url or lot.hd_thumbnail_url):
        raise HTTPException(status_code=422, detail="Lot has no image to inspect")
    _refuse_if_locked(lot)

    lot.enrichment.status = "queued"
    lot.enrichment.queued_task = "inspect"
    # rank 0: a lot the user just clicked jumps the batch queued behind it.
    lot.enrichment.queued_at = datetime.now(timezone.utc)
    lot.enrichment.queue_rank = 0
    lot.enrichment.claimed_at = None
    db.commit()
    return {"lot_id": lot_id, "status": "queued"}


@router.post("/{lot_id}/recheck", status_code=202)
def recheck_lot(lot_id: str, db: Session = Depends(get_db)):
    """Deliberately release the AI lock on ONE lot and price it again.

    The lock exists so a lot is never paid for twice by accident, and
    nothing bulk may use this route - it takes a single lot_id, so every
    re-check is a decision the user made about that lot. Worth it when the
    first run was wrong for a reason that has since been fixed: the CD case
    priced as an empty organiser because the router did not see a container
    named with its contents.

    Clearing ai_source is what unlocks it. The pass re-routes from scratch,
    so a lot that now reads as a pile goes to the itemized pass instead of
    being comped as one product.
    """
    lot = db.query(models.Lot).filter(models.Lot.lot_id == lot_id).first()
    if not lot:
        raise HTTPException(status_code=404, detail="Lot not found")
    e = lot.enrichment
    if e is None:
        raise HTTPException(status_code=404, detail="Lot has no enrichment row")
    if e.status == "queued":
        return {"lot_id": lot_id, "status": "queued", "unlocked": False}

    was_locked = ai_done(e)
    e.ai_source = None          # releases the lock
    e.status = "queued"
    e.queued_task = "enrich"    # re-routes: a pile goes to inspect from here
    e.queued_at = datetime.now(timezone.utc)
    e.queue_rank = 0
    e.claimed_at = None
    db.commit()
    return {"lot_id": lot_id, "status": "queued", "unlocked": was_locked}


@router.post("/{lot_id}/flag-comp", response_model=schemas.LotOut)
def flag_comp(lot_id: str, payload: schemas.CompFlagRequest,
              db: Session = Depends(get_db)):
    """Mark (or clear) a lot's comps as wrong — the user's own signal,
    independent of a hand-corrected value. Doesn't touch est_resale or
    user_overrides: flagging is a note about the EVIDENCE, not a
    correction, so it survives the next reprice instead of blocking one.
    A pile of flagged lots is a worklist for comp-matching fixes."""
    lot = db.query(models.Lot).filter(models.Lot.lot_id == lot_id).first()
    if not lot:
        raise HTTPException(status_code=404, detail="Lot not found")
    e = lot.enrichment
    e.comp_flagged = payload.flagged
    e.comp_flag_note = (payload.note or None) if payload.flagged else None
    db.commit()
    db.refresh(lot)
    return lot


@router.patch("/{lot_id}/enrichment", response_model=schemas.LotOut)
def patch_enrichment(lot_id: str, payload: schemas.EnrichmentPatch,
                     db: Session = Depends(get_db)):
    """Apply user corrections. Each corrected field is recorded in
    user_overrides so re-running enrichment never overwrites it. ROI is
    recomputed when the correction changes the resale estimate or verdict."""
    lot = (
        db.query(models.Lot)
        .filter(models.Lot.lot_id == lot_id)
        .first()
    )
    if not lot:
        raise HTTPException(status_code=404, detail="Lot not found")

    e = lot.enrichment
    changes = payload.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(status_code=422, detail="No fields to update")

    overrides = set(e.user_overrides or [])
    for field, value in changes.items():
        if field == "logistics_ease":
            lot.logistics_ease = value  # lives on the Lot, not the enrichment
        else:
            setattr(e, field, value)
        overrides.add(field)
    e.user_overrides = sorted(overrides)
    if "est_resale" in changes:
        # The gold audit certified the OLD number; a hand-set price stands on
        # the user's authority and is never re-audited.
        e.gold_check = None
        e.gold_check_note = None

    if changes.keys() & {"est_resale", "verdict", "logistics_ease"}:
        _apply_roi(lot, e)

    db.commit()
    db.refresh(lot)
    return lot
