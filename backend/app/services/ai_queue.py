"""Putting lots on the AI queue, and taking them off again.

Callers commit: the worker queues while holding its job's row, and both have
to land together."""

from datetime import datetime, timezone

from sqlalchemy.orm import Session

from .. import models
from .spend_scope import _can_be_gold


def queue(db: Session, lot_db_ids: list[int]) -> tuple[list[int], int]:
    """Queue AI for these lots in the order given. Returns the lots queued
    and how many were left out as sure not to be gold mines.

    Only pending and failed lots: one that is done or already queued is
    never paid for twice. Light rows and one bulk UPDATE, not ORM objects -
    loading each enrichment made queueing 800 lots look like a dead button."""
    if not lot_db_ids:
        return [], 0
    rows = dict(db.query(models.Enrichment.lot_id, models.Enrichment.id)
                  .filter(models.Enrichment.lot_id.in_(lot_db_ids),
                          models.Enrichment.status.in_(["pending", "failed"])).all())
    keep, skipped = _can_be_gold(db, [i for i in lot_db_ids if i in rows])
    queued_at = datetime.now(timezone.utc)
    # queue_rank carries the order: the picking happens in another process.
    mappings = [{"id": rows[i], "status": "queued", "queued_task": "enrich",
                 "queued_at": queued_at, "queue_rank": rank, "claimed_at": None}
                for rank, i in enumerate(keep)]
    if mappings:
        db.bulk_update_mappings(models.Enrichment, mappings)
    return keep, skipped


def unqueue(db: Session, lot_ids_query) -> int:
    """Take waiting AI lots off the queue. One already claimed finishes."""
    return (db.query(models.Enrichment)
              .filter(models.Enrichment.lot_id.in_(lot_ids_query),
                      models.Enrichment.status == "queued",
                      models.Enrichment.queued_task == "enrich",
                      models.Enrichment.claimed_at.is_(None))
              .update({"status": "pending", "progress": None},
                      synchronize_session=False))
