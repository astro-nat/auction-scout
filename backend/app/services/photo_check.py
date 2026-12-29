"""Do any of the sold photos behind a gold mine's price show the same item?

A title match cannot tell a hologram eagle from a glass bird; a photo can.
On the 15 lots compared by hand (2026-12-29, three runs each) Sonnet 5.6
accepted none of 71 wrong comps and gave the same answer 97% of the time,
but found only 8 of 18 good ones. So "none" is a prompt to look, not proof
the price is wrong: this is shown on the lot and never moves a price or a
grade. Haiku 4.5 accepted 21 of the 71, which is why it isn't the model.

Pure except `ask`, which the caller hands a client.
"""

import base64
import os
import re

ENABLED = os.environ.get("PHOTO_CHECK", "1").lower() not in ("0", "false", "off")
MODEL = os.environ.get("PHOTO_CHECK_MODEL", "claude-sonnet-5-6")
LOT_PHOTOS = 2          # as tested; about a cent a lot, all in
MAX_COMPS = 8
MAX_TOKENS = 3000
GOOD = ("twin", "close")
LABELS = GOOD + ("similar", "different")

PROMPT = """A reseller wants to know which candidates are fair evidence of what the lot would sell for. Compare the photos, not just the titles: same kind of object, design, construction, size, stone or subject, material, era. Label each candidate:
twin = the same design, or so near that a buyer would treat them as the same piece
close = clearly the same type and style, small differences, a fair price guide
similar = related, but differences would change the price noticeably
different = not a fair price guide
Reply with JSON only: {"labels":[{"n":1,"label":"...","why":"up to 10 words"}, ...]} with every candidate listed."""


def small(url: str) -> str:
    """eBay's 500px copy. The stored link is the 1600px one, which costs ten
    times the image tokens and was not what the test compared."""
    return re.sub(r"/s-l\d+\.(\w+)$", r"/s-l500.\1", url)


def pick(comps, value) -> list[dict]:
    """The sold comps to look at: the ones with a photo, nearest the resale
    value first, since those are what the price rests on."""
    rows = [c for c in comps or [] if isinstance(c, dict) and c.get("image")
            and (c.get("kind") or "sold") == "sold" and c.get("price") is not None]
    if value is not None:
        rows.sort(key=lambda c: abs(float(c["price"]) - float(value)))
    return rows[:MAX_COMPS]


def _image(data: bytes, mime: str) -> dict:
    return {"type": "image", "source": {"type": "base64", "media_type": mime,
                                        "data": base64.b64encode(data).decode()}}


def content(title: str, description: str, lot_photos: list[bytes],
            candidates: list[tuple[dict, bytes]], mime) -> list[dict]:
    out = [{"type": "text", "text": f"THE LOT being sold: {title}\nSeller's description: "
                                    f"{(description or '')[:800] or '(none)'}\nLot photos:"}]
    out += [_image(p, mime(p)) for p in lot_photos]
    for i, (comp, photo) in enumerate(candidates, 1):
        out += [{"type": "text", "text": f"Candidate {i}: {comp.get('title') or ''}"},
                _image(photo, mime(photo))]
    return out + [{"type": "text", "text": PROMPT}]


def ask(client, blocks: list[dict]) -> str:
    reply = client.messages.create(model=MODEL, max_tokens=MAX_TOKENS,
                                   messages=[{"role": "user", "content": blocks}])
    # Not content[0]: a model that thinks first puts that block there.
    return "".join(b.text for b in reply.content if b.type == "text")


def read(result, candidates: list[dict]) -> dict | None:
    """{check, note, labels} from the model's reply, or None when it did not
    label every candidate - half an answer could read as "none match"."""
    got = {}
    for row in (result or {}).get("labels") or []:
        if (isinstance(row, dict) and row.get("label") in LABELS
                and isinstance(row.get("n"), int) and 1 <= row["n"] <= len(candidates)):
            got[row["n"]] = (row["label"], str(row.get("why") or "")[:100])
    if not candidates or len(got) != len(candidates):
        return None
    good = [float(c["price"]) for i, c in enumerate(candidates, 1) if got[i][0] in GOOD]
    n = len(candidates)
    if good:
        lo, hi = min(good), max(good)
        at = f"${lo:.0f}" if round(lo) == round(hi) else f"${lo:.0f}-{hi:.0f}"
        note = f"{len(good)} of {n} sold photos match this item, sold at {at}"
    else:
        note = f"none of {n} sold photos match this item"
    return {"check": "match" if good else "none", "note": note,
            "labels": [{"image": c["image"], "label": got[i][0], "why": got[i][1]}
                       for i, c in enumerate(candidates, 1)]}
