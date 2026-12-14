#!/usr/bin/env python3
"""The estate's book recommendations: one append-only log, read by the page at mo.lan/books.

Operator, 2026-12-14: a page of book recommendations with a link to each (Audible UK if possible,
Amazon UK otherwise), a delete option "so I can reject uninteresting stuff", and bookscout's
recommendations appended automatically.

The log is private-data/books/recommendations.jsonl, three kinds of row:
    {"op": "add", "id": ..., "title": ..., "author": ..., "asin": ..., ...}
    {"op": "delete", "id": ..., "ts": ...}       # the operator rejected it on the page
    {"op": "restore", "id": ..., "ts": ...}      # he undid that
Nothing is ever rewritten, so a rejection is a record other code can learn from (deleted()).
bookscout appends on every send. Anything else may recommend a book too:

    bookscout recommend "<title>" "<author>" [--asin B0...] [--why "..."] [--by coach]
"""
import json, re, sys, time, urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import errlog

STORE = Path.home() / "projects/private-data/books/recommendations.jsonl"
AUDIBLE = "https://www.audible.co.uk/pd/%s"
AMAZON = "https://www.amazon.co.uk/s?i=stripbooks&k=%s"
FIELDS = ("title", "author", "asin", "why", "note", "review_title", "review_url", "source",
          "rating", "runtime_min", "by")


def rec_id(title, author, asin=None):
    return asin or re.sub(r"[^a-z0-9]+", "-", f"{title} {author}".lower()).strip("-")[:80]


def links(r):
    """-> (label, url): Audible UK when the book has an Audible id, Amazon UK otherwise."""
    if r.get("asin"):
        return "Audible", AUDIBLE % r["asin"]
    return "Amazon", AMAZON % urllib.parse.quote_plus(f"{r.get('title', '')} {r.get('author', '')}".strip())


def _rows():
    if not STORE.exists():
        return []
    out, skips = [], errlog.Skips("recs: parsing recommendations.jsonl")
    lines = STORE.read_text().splitlines()
    for ln in lines:
        try:
            r = json.loads(ln); r["op"]; r["id"]
            out.append(r)
        except Exception as exc:
            skips.add(exc)
    skips.report(total=len(lines))
    return out


def _append(row):
    STORE.parent.mkdir(parents=True, exist_ok=True)
    with open(STORE, "a") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def state():
    """-> (live recommendations newest first, ids currently deleted)."""
    recs, gone = {}, set()
    for r in _rows():
        if r["op"] == "add":
            recs.setdefault(r["id"], r)
        elif r["op"] == "delete":
            gone.add(r["id"])
        elif r["op"] == "restore":
            gone.discard(r["id"])
    live = sorted((r for i, r in recs.items() if i not in gone), key=lambda r: -float(r.get("ts") or 0))
    for r in live:
        r["link_label"], r["link"] = links(r)
    return live, gone


def deleted():
    """The recommendations he rejected, for anything that wants to learn from them."""
    gone = state()[1]
    return [r for r in _rows() if r["op"] == "add" and r["id"] in gone]


def add(title, author, **kw):
    """Append a recommendation unless that book was already recommended (even if since deleted:
    a rejected book must not come back). Returns the id, or None if it was already there."""
    title, author = " ".join(str(title).split()), " ".join(str(author or "").split())
    if not title:
        raise ValueError("a recommendation needs a title")
    rid = rec_id(title, author, kw.get("asin"))
    if any(r["op"] == "add" and r["id"] == rid for r in _rows()):
        return None
    row = {"op": "add", "id": rid, "ts": int(kw.pop("ts", None) or time.time()),
           "title": title, "author": author}
    row.update({k: v for k, v in kw.items() if k in FIELDS and v not in (None, "")})
    _append(row)
    return rid


def mark(op, rid):
    if op not in ("delete", "restore"):
        raise ValueError(f"unknown op {op!r}")
    if not any(r["op"] == "add" and r["id"] == rid for r in _rows()):
        raise KeyError(rid)
    _append({"op": op, "id": rid, "ts": int(time.time())})


def from_pick(book, art, tier, label):
    """bookscout's pick -> the fields the page shows."""
    note = book.get("sentiment_note") or ""
    if tier == "listeners":
        note = "The review's verdict could not be read, but Audible listeners rate it highly."
    return dict(title=book.get("audible_title") or book["title"], author=book.get("author", ""),
                asin=book.get("asin"), why=book.get("interest_reason", ""), note=note,
                review_title=art.get("title", ""), review_url=art.get("url", ""), source=label,
                rating=book.get("rating"), runtime_min=book.get("runtime_min"), by="bookscout")
