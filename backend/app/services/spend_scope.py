"""What the bulk paths may spend comps or AI money on. Shared by the API and
the worker, so a run that continues in the worker keeps the same limits."""

from datetime import datetime

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from .. import models


def _not_hidden():
    """Lots the user hide-dismissed never earn another cent or comp lookup —
    every bulk path filters on this. Unhiding puts a lot back in scope."""
    return or_(models.Lot.hidden.is_(False), models.Lot.hidden.is_(None))


def _not_dismissed_auction():
    """Lots of a sale the user dismissed. Hiding an auction takes its lots
    out of the views; it has to take them out of the spending too."""
    return models.Lot.auction.has(
        or_(models.Auction.hidden.is_(False), models.Auction.hidden.is_(None)))


def _worth_pricing():
    """What every bulk pricing path may spend on: not hidden by the user,
    not in an auction the user dismissed, not a pickup-only lot in an
    auction outside the scan radius, and not a lot whose own closing time
    has passed - nothing there can be bought."""
    return and_(_not_hidden(),
                _not_dismissed_auction(),
                or_(models.Lot.unreachable_pickup.is_(False),
                    models.Lot.unreachable_pickup.is_(None)),
                or_(models.Lot.closes_at.is_(None),
                    models.Lot.closes_at >= datetime.now()))


def _can_be_gold(db: Session, lot_db_ids: list[int]) -> tuple[list[int], int]:
    """The lots worth pricing, in the order given, and how many were left
    out because they are SURE to fail the mailer, 10 lb or luxury watch
    rule - a sofa can
    never be a gold mine, so its comp lookup and AI check buy nothing (the
    user's call, 2026-11-10). Bulk paths only: pricing one lot by hand is a
    deliberate choice and goes through."""
    from . import gold_rules, luxury, mailer
    if not lot_db_ids:
        return [], 0
    size = mailer.current_size()
    no_luxury = gold_rules.current()["no_luxury_watches"]
    rows = (db.query(models.Lot.id, models.Lot.title, models.Lot.description,
                     models.Lot.logistics_ease, models.Lot.category)
              .filter(models.Lot.id.in_(lot_db_ids)).all())
    blocked = {r.id for r in rows
               if mailer.wont_be_gold(r.title, r.description, r.logistics_ease, size)
               or (no_luxury and luxury.is_luxury_watch(r.title, r.category))}
    keep = [i for i in lot_db_ids if i not in blocked]
    return keep, len(lot_db_ids) - len(keep)
