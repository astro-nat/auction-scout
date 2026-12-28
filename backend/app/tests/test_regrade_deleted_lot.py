"""A lot deleted mid-regrade is skipped, not fatal. Pure.

The closed-lot flush can delete a lot while a regrade works through its
list; one missing row aborted the whole job on 2026-11-30, so the regrade
that carried the melt-weight fixes changed nothing.
"""

from sqlalchemy import exc as sa_exc

from app.workers import enrich


class _Db:
    commits = 0

    def commit(self):
        _Db.commits += 1

    def rollback(self):
        pass


def test_a_deleted_lot_is_skipped_and_the_rest_are_saved(monkeypatch):
    graded = []

    def one(db, lot):
        if lot == "deleted":
            raise sa_exc.InvalidRequestError("Instance <Lot> has been deleted")
        graded.append(lot)
        return True

    monkeypatch.setattr(enrich, "_regrade_one", one)
    _Db.commits = 0
    changed, lost = enrich._regrade_rows(_Db(), ["a", "deleted", "b", "deleted"])
    assert graded == ["a", "b"]
    assert (changed, lost) == (2, 0)
    assert _Db.commits == 1           # the last row was a skip; the batch still saved
