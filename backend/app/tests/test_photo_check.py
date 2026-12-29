"""The photo check on gold mines. Pure - downloads and the model are stubbed."""

import json
from types import SimpleNamespace

import pytest

from app import models
from app.services import photo_check
from app.workers import enrich


def _comp(price, n, **kw):
    return {"price": price, "title": f"comp {n}", "kind": "sold",
            "image": f"https://i.ebayimg.com/images/g/{n}/s-l1600.jpg", **kw}


COMPS = [_comp(100, "a"), _comp(40, "b"), _comp(20, "c")]


class _Db:
    def __init__(self, on_refresh=None):
        self.on_refresh = on_refresh

    def commit(self):
        pass

    def rollback(self):
        pass

    def refresh(self, e):
        if self.on_refresh:
            self.on_refresh(e)


def _gold(**kw):
    e = models.Enrichment(**{"lot_id": 1, "roi_status": "GOLD MINE", "comps": COMPS,
                             "est_resale": 40, **kw})
    return models.Lot(lot_id="1", title="Bear", description="", fullsize_url="https://x/lot.jpg"), e


def _stub(monkeypatch, *labels, photos=True):
    """Labels are given in the order the comps are shown."""
    asked, fetched = [], []
    monkeypatch.setattr(photo_check, "ENABLED", True)
    monkeypatch.setattr(enrich, "_download_image",
                        lambda u: fetched.append(u) or (b"x" if photos else None))
    reply = json.dumps({"labels": [{"n": i, "label": x, "why": "w"}
                                   for i, x in enumerate(labels, 1)]})
    monkeypatch.setattr(photo_check, "ask", lambda c, blocks: asked.append(blocks) or reply)
    return asked, fetched


def test_no_match_is_saved_and_moves_no_price(monkeypatch):
    _stub(monkeypatch, "similar", "different", "different")
    lot, e = _gold()
    assert enrich._check_photos(_Db(), lot, e) is True
    assert e.photo_check == "none"
    assert e.photo_check_note == "none of 3 sold photos match this item"
    assert (e.est_resale, e.roi_status) == (40, "GOLD MINE")


def test_matches_say_what_they_sold_for(monkeypatch):
    # Shown nearest the $40 value first: b $40, c $20, a $100.
    _stub(monkeypatch, "twin", "different", "close")
    lot, e = _gold()
    enrich._check_photos(_Db(), lot, e)
    assert (e.photo_check, e.photo_check_note) == (
        "match", "2 of 3 sold photos match this item, sold at $40-100")
    assert {x["image"].split("/")[-2]: x["label"] for x in e.photo_labels} == {
        "b": "twin", "c": "different", "a": "close"}


def test_ebay_photos_are_fetched_at_the_tested_size(monkeypatch):
    _, fetched = _stub(monkeypatch, "twin", "twin", "twin")
    enrich._check_photos(_Db(), *_gold())
    assert sum(u.endswith("/s-l500.jpg") for u in fetched) == 3
    assert not any("s-l1600" in u for u in fetched)


@pytest.mark.parametrize("kw", [
    {"roi_status": "PASS"},
    {"photo_check": "none"},
    {"comps": None},
    {"comps": [{"price": 5, "title": "saved before photos were", "kind": "sold"}]},
    {"comps": [_comp(5, "z", kind="asking")]},
])
def test_nothing_is_spent_on_these(monkeypatch, kw):
    asked, fetched = _stub(monkeypatch, "twin")
    assert enrich._check_photos(_Db(), *_gold(**kw)) is False
    assert not asked and not fetched


def test_the_off_switch(monkeypatch):
    asked, _ = _stub(monkeypatch, "twin", "twin", "twin")
    monkeypatch.setattr(photo_check, "ENABLED", False)
    assert enrich._check_photos(_Db(), *_gold()) is False and not asked


def test_a_half_answer_is_not_read_as_no_match(monkeypatch):
    _stub(monkeypatch, "different")           # one label for three comps
    lot, e = _gold()
    assert enrich._check_photos(_Db(), lot, e) is False
    assert e.photo_check is None              # still due


def test_no_photos_means_no_call(monkeypatch):
    asked, _ = _stub(monkeypatch, "twin", photos=False)
    assert enrich._check_photos(_Db(), *_gold()) is False and not asked


def test_an_answer_about_replaced_comps_is_dropped(monkeypatch):
    _stub(monkeypatch, "twin", "twin", "twin")
    lot, e = _gold()
    assert enrich._check_photos(_Db(lambda x: setattr(x, "comps", [_comp(9, "new")])), lot, e) is False
    assert e.photo_check is None


def test_only_eight_comps_nearest_the_value():
    got = photo_check.pick([_comp(p, p) for p in range(10, 200, 10)], 100)
    assert len(got) == 8 and got[0]["price"] == 100
    assert all(60 <= c["price"] <= 140 for c in got)


def test_new_comps_clear_the_check_and_the_same_ones_keep_it():
    _, e = _gold(photo_check="none", photo_check_note="n", photo_labels=[])
    enrich._set_comps(e, [dict(c) for c in reversed(COMPS)])
    assert e.photo_check == "none"
    enrich._set_comps(e, COMPS[:2])
    assert (e.photo_check, e.photo_check_note, e.photo_labels) == (None, None, None)
    assert e.comps == COMPS[:2]


def test_the_reply_is_read_past_a_thinking_block():
    reply = SimpleNamespace(content=[SimpleNamespace(type="thinking", thinking="hm"),
                                     SimpleNamespace(type="text", text="{}")])
    client = SimpleNamespace(messages=SimpleNamespace(create=lambda **k: reply))
    assert photo_check.ask(client, []) == "{}"
