"""bookscout's gate, queue and canary. No network, no Audible, no agent: every outside call is injected."""
import sys, types
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import bookscout as bs

OWNED = {"OWNED1"}
ART_Q = {"title": "The forgotten man who pre-dated Mussolini", "source": "economist",
         "abstract": "“The First Fascist” argues a French aristocrat was an antecedent", "url": "u1"}
ART_G = {"title": "The First Fascist by A N Other review – a chilling life", "source": "guardian",
         "abstract": "A biography", "url": "u2"}


def book(**kw):
    b = {"title": "The First Fascist", "author": "A N Other", "asin": "A1", "match": "exact",
         "sentiment": "positive", "interest": "high", "interest_reason": "history", "sentiment_note": "n"}
    b.update(kw)
    return b


yes, no = (lambda asin: True), (lambda asin: False)


def test_a_positive_review_of_a_named_book_qualifies_without_asking_the_listeners():
    def boom(asin):
        raise AssertionError("the catalogue must not be asked when the review is positive")
    assert bs.worthy(book(), ART_Q, False, OWNED, boom) == "review"
    assert bs.worthy(book(sentiment="rave"), ART_G, True, OWNED, boom) == "review"


def test_an_unread_verdict_qualifies_only_on_listener_backing():
    # The two near-misses of the 68-day record: exact, high, named in the abstract, sentiment unclear.
    assert bs.worthy(book(sentiment="unclear"), ART_Q, False, OWNED, yes) == "listeners"
    assert bs.worthy(book(sentiment="unclear"), ART_Q, False, OWNED, no) is None


def test_a_mixed_or_negative_review_never_qualifies_whatever_the_listeners_say():
    for s in ("mixed", "negative", None, ""):
        assert bs.worthy(book(sentiment=s), ART_G, True, OWNED, yes) is None


def test_the_shared_conjuncts_each_still_refuse():
    assert bs.worthy(book(asin="OWNED1"), ART_Q, True, OWNED, yes) is None          # owned
    assert bs.worthy(book(), ART_Q, True, None, yes) is None                        # library unreadable
    assert bs.worthy(book(match="likely"), ART_Q, True, OWNED, yes) is None
    assert bs.worthy(book(interest="medium"), ART_Q, True, OWNED, yes) is None
    assert bs.worthy(book(asin=None), ART_Q, True, OWNED, yes) is None
    # Abstract only and the article does not name the book: no provenance, no suggestion.
    assert bs.worthy(book(), ART_G, False, OWNED, yes) is None
    assert bs.worthy(book(), ART_G, True, OWNED, yes) == "review"


def test_listener_backed_needs_both_the_average_and_the_count_and_fails_closed():
    assert bs.listener_backed("A", lambda a: (4.7, 300)) and bs.listener_backed("A", lambda a: (4.5, 15))
    assert not bs.listener_backed("A", lambda a: (5.0, 3))          # five stars from three people
    assert not bs.listener_backed("A", lambda a: (4.2, 5000))
    def dead(a):
        raise RuntimeError("catalogue down")
    assert not bs.listener_backed("A", dead)


def pend(asin, ts, sentiment="positive", tier="review", rating=4.0):
    return {"book": book(asin=asin, sentiment=sentiment, rating=rating), "art": ART_G, "tier": tier, "ts": ts}


def test_the_run_cap_holds_and_the_overflow_waits_instead_of_being_lost():
    now = 1_000_000.0
    st = {"suggested": [], "pending": [pend("A", now), pend("B", now, "rave"), pend("C", now)], "sent": []}
    picks = bs.take_picks(st, now)
    assert [p["book"]["asin"] for p in picks] == ["B", "A"]          # the rave first, then by age
    assert [p["book"]["asin"] for p in st["pending"]] == ["C"]


def test_the_weekly_cap_counts_sends_in_the_last_seven_days_only():
    now = 1_000_000.0
    day = 86400
    st = {"suggested": [], "pending": [pend("A", now), pend("B", now)],
          "sent": [now - day, now - 2 * day, now - 3 * day, now - 8 * day]}
    assert [p["book"]["asin"] for p in bs.take_picks(st, now)] == ["A"]      # 3 this week, room for 1
    st["sent"] += [now]
    assert bs.take_picks(st, now) == [] and len(st["pending"]) == 1


def test_pending_expires_and_skips_what_was_already_suggested():
    now = 1_000_000.0
    st = {"suggested": ["B"], "sent": [],
          "pending": [pend("A", now - (bs.PENDING_DAYS + 1) * 86400), pend("B", now), pend("C", now)]}
    assert [p["book"]["asin"] for p in bs.take_picks(st, now)] == ["C"]
    assert st["pending"] == []


def recs(n_books, ts="2026-12-01T10:00:00"):
    return [{"ts": ts, "text": False, "books": [{}] * n_books}]


def test_canary_is_quiet_until_the_window_has_passed_then_speaks_once_a_week(monkeypatch=None):
    said = []
    real = bs.errlog.err
    bs.errlog.err = lambda msg, exc=None, **k: said.append(msg)
    try:
        now = 1_800_000_000.0
        st = {}
        assert bs.canary(st, now, recs(50)) is None and st["canary_since"] == now      # watch begins
        late = now + (bs.CANARY_DAYS + 1) * 86400
        far = "9999"                                                                  # after any `since`
        assert bs.canary(st, late, recs(bs.CANARY_MIN_BOOKS - 1, far)) is None          # too few books
        msg = bs.canary(st, late, recs(bs.CANARY_MIN_BOOKS, far))
        assert msg and "no book suggested in 31 days" in msg and len(said) == 1
        assert bs.canary(st, late + 86400, recs(50, far)) is None                       # said this week
        assert bs.canary(st, late + 8 * 86400, recs(50, far)) and len(said) == 2
        st["canary_since"] = late + 8 * 86400                                           # a suggestion
        assert bs.canary(st, late + 9 * 86400, recs(50, far)) is None
    finally:
        bs.errlog.err = real


def test_feed_items_filters_each_source_and_survives_one_dead_feed():
    said = []
    real = bs.errlog.err
    bs.errlog.err = lambda msg, exc=None, **k: said.append(msg)
    import datetime
    d = datetime.datetime.now(datetime.timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
    def fetch(url):
        if "economist" in url:
            raise RuntimeError("feed down")
        return [{"title": "A Life by X review – good", "summary": "Fine Continue reading...", "date": d,
                 "link": "https://www.theguardian.com/books/2026/dec/14/a-life"},
                {"title": "Dune review – loud", "summary": "", "date": d,
                 "link": "https://www.theguardian.com/film/2026/dec/14/dune"},
                {"title": "The best fiction of 2026", "summary": "", "date": d,
                 "link": "https://www.theguardian.com/books/2026/dec/05/best-fiction"}]
    try:
        out = bs.feed_items(10, fetch)
    finally:
        bs.errlog.err = real
    assert [a["url"].rsplit("/", 1)[1] for a in out] == ["a-life"]
    assert out[0]["source"] == "guardian" and out[0]["abstract"] == "Fine"
    assert len(said) == 1 and "The Economist feed could not be read" in said[0]


def test_review_text_says_why_it_came_back_empty_and_backs_off_only_for_the_economist():
    warned = []
    real = bs.errlog.warn
    bs.errlog.warn = lambda msg, exc=None: warned.append(msg)
    try:
        st = {}
        eco = {"url": "e", "source": "economist"}
        gua = {"url": "g", "source": "guardian"}
        used = []
        def call(tool, args, timeout=0):
            used.append(tool)
            return {"e": "x" * 2000 + " DataDome ", "g": "short"}[args["url"]]
        assert bs.review_text(eco, st, call) is None and st["blocked_until"] > 0        # bodied block
        assert bs.review_text(eco, st, call) is None and used == ["read"]               # backed off
        assert bs.review_text(gua, st, call) is None and used == ["read", "fetch"]      # not backed off
        assert len(warned) == 1 and "only 5 characters" in warned[0]
        assert bs.review_text(gua, st, lambda *a, **k: "y" * 3000) == "y" * 3000
    finally:
        bs.errlog.warn = real


def test_suggestion_names_its_source_and_carries_no_em_dash():
    t = bs.suggestion(book(runtime_min=600, rating=4.7), ART_G, "listeners")
    assert "[The Guardian review](u2)" in t and "Audible listeners rate it highly" in t
    assert "—" not in bs.suggestion(book(), dict(ART_G, title="plain title"))


if __name__ == "__main__":
    for k, v in sorted(globals().items()):
        if k.startswith("test_") and callable(v):
            v(); print("ok", k)


# --- the recommendations page store (recs.py) ---------------------------------------------------
import tempfile as _tf
import recs as _recs
_recs.STORE = Path(_tf.mkdtemp(prefix="recs-")) / "recommendations.jsonl"
assert _recs.add("The Wager", "David Grann", asin="B0TEST0001", why="naval history", ts=100) == "B0TEST0001"
assert _recs.add("The Wager", "David Grann", asin="B0TEST0001") is None            # no duplicates
assert _recs.add("A Paper-Only Book", "Some Author", ts=200) == "a-paper-only-book-some-author"
live, gone = _recs.state()
assert [r["title"] for r in live] == ["A Paper-Only Book", "The Wager"]            # newest first
assert live[1]["link"] == "https://www.audible.co.uk/pd/B0TEST0001" and live[1]["link_label"] == "Audible"
assert live[0]["link_label"] == "Amazon" and live[0]["link"].startswith("https://www.amazon.co.uk/s?") \
    and "A+Paper-Only+Book+Some+Author" in live[0]["link"]
_recs.mark("delete", "B0TEST0001")
assert [r["title"] for r in _recs.state()[0]] == ["A Paper-Only Book"]
assert [r["title"] for r in _recs.deleted()] == ["The Wager"]
assert _recs.add("The Wager", "David Grann", asin="B0TEST0001") is None            # a rejected book stays rejected
_recs.mark("restore", "B0TEST0001")
assert len(_recs.state()[0]) == 2
try:
    _recs.mark("delete", "no-such-id"); raise AssertionError("deleted an unknown id")
except KeyError:
    pass
pick = _recs.from_pick({"title": "T", "audible_title": "T: Unabridged", "author": "A", "asin": "B0X", "rating": 4.7,
                        "runtime_min": 615, "interest_reason": "why", "sentiment_note": "a rave"},
                       {"title": "Review", "url": "https://example.org/r"}, "listeners", "The Guardian")
assert pick["title"] == "T: Unabridged" and pick["source"] == "The Guardian" and "listeners" in pick["note"]
print("recs: ok")
