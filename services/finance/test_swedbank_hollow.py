"""swedbank_fetch against a bank that answers 200 with no rows: a failure when a stored row lies in
the range served, normal when the account is empty or its rows have left the bank's window."""
import contextlib
import io
import json
import sys
import tempfile
import urllib.error
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import swedbank_fetch as sf

HOLLOW = "hollow answer"
UNTOUCHED = "artifact left untouched"
EMPTY = {"transactions": []}


def ago(days):
    return (date.today() - timedelta(days=days)).isoformat()


def row(day, ref="r1"):
    return {"entry_reference": ref, "booking_date": day, "credit_debit_indicator": "DBIT",
            "transaction_amount": {"amount": "10.00", "currency": "SEK"},
            "balance_after_transaction": {"amount": "90.00", "currency": "SEK"},
            "remittance_information": ["SHOP"]}


class Env:
    """main() against temp dirs. `answers` maps uid to a response or an exception; `floor` is the
    earliest date the bank serves, with the real 422 for anything older."""

    def __init__(self, d, stored, answers, floor=None):
        d = Path(d)
        self.answers, self.floor = answers, floor
        sf.SEC, sf.OUTDIR, sf.DERIVED = d, d / "out", d / "swedbank.json"
        sf.env = lambda: {}
        sf.token = lambda cfg: "JWT"
        sf.api = self.api
        sf.OUTDIR.mkdir()
        accounts = [{"uid": u, "product": u, "account_id": {"iban": "SE0001"}} for u in answers]
        (d / "enablebanking_session.json").write_text(
            json.dumps({"session_id": "s", "accounts": accounts}))
        for uid, rows in stored.items():
            (sf.OUTDIR / f"{uid}-0001.jsonl").write_text(
                "".join(json.dumps(r) + "\n" for r in rows))
        sf.DERIVED.write_text('{"generated": 1}')

    def api(self, cfg, tok, path, date_from=None, **params):
        if path.startswith("/sessions/"):
            return {"status": "AUTHORIZED", "access": {"valid_until": ago(-100) + "T00:00:00Z"}}
        if self.floor and date_from < self.floor:
            body = {"error": "WRONG_TRANSACTIONS_PERIOD", "detail": {"date_from": self.floor}}
            raise urllib.error.HTTPError(path, 422, "", None, io.BytesIO(json.dumps(body).encode()))
        a = self.answers[path.split("/")[2]]
        if isinstance(a, Exception):
            raise a
        return a

    def run(self, *argv):
        sys.argv = ["swedbank_fetch.py", *argv]
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = sf.main()
        return rc, out.getvalue(), json.loads(sf.DERIVED.read_text())


def assert_untouched(res, hollow):
    rc, out, art = res
    assert rc == 1 and art == {"generated": 1}, (rc, art, out)
    assert out.count(HOLLOW) == hollow and out.count(UNTOUCHED) == 1, out


def assert_clean(res):
    rc, out, art = res
    assert rc == 0 and art["generated"] > 1 and art["stale_accounts"] == [], (rc, art, out)
    assert HOLLOW not in out and UNTOUCHED not in out, out


def test_empty_page(d):
    e = Env(d, {"a": [row(ago(3))]}, {"a": EMPTY})
    before = (sf.OUTDIR / "a-0001.jsonl").read_text()
    assert_untouched(e.run(), 1)
    assert (sf.OUTDIR / "a-0001.jsonl").read_text() == before


def test_renamed_key(d):
    assert_untouched(Env(d, {"a": [row(ago(3))]}, {"a": {"txns": [row(ago(3))]}}).run(), 1)


def test_empty_page_under_full(d):
    assert_untouched(Env(d, {"a": [row(ago(3))]}, {"a": EMPTY}, floor=ago(90)).run("--full"), 1)


def test_echo_is_healthy(d):
    r = row(ago(3))
    assert_clean(Env(d, {"a": [r]}, {"a": {"transactions": [r]}}).run())


def test_nothing_stored_is_healthy(d):
    assert_clean(Env(d, {}, {"a": EMPTY}, floor=ago(90)).run())


def test_row_out_of_window_is_healthy(d):
    assert_clean(Env(d, {"a": [row(ago(120))]}, {"a": EMPTY}, floor=ago(90)).run())


def test_row_on_the_window_floor_is_hollow(d):
    """The stored row sits ON the date the 422 names, which that date still covers, so an answer
    with no rows at all is hollow. One calendar day wide per stalled store, and it is the last day
    the row is refetchable at all."""
    assert_untouched(Env(d, {"a": [row(ago(90))]}, {"a": EMPTY}, floor=ago(90)).run(), 1)


def test_one_hollow_one_echo(d):
    r = row(ago(3))
    rc, out, art = Env(d, {"a": [r], "b": [r]}, {"a": EMPTY, "b": {"transactions": [r]}}).run()
    assert rc == 1 and art["generated"] > 1 and art["stale_accounts"] == ["a-0001"], (rc, art, out)
    assert out.count(HOLLOW) == 1 and UNTOUCHED not in out, out


def test_hollow_run_with_empty_accounts(d):
    """The real shape: the live accounts fail, the empty ones answer nothing as always."""
    r = row(ago(3))
    e = Env(d, {"a": [r], "b": [r]}, {"a": EMPTY, "b": EMPTY, "c": EMPTY}, floor=ago(90))
    assert_untouched(e.run(), 2)


def test_all_raise(d):
    r = row(ago(3))
    assert_untouched(Env(d, {"a": [r]}, {"a": OSError("down"), "b": OSError("down")}).run(), 0)


def test_session_without_accounts(d):
    assert_untouched(Env(d, {}, {}).run(), 0)


if __name__ == "__main__":
    for t in [v for k, v in list(globals().items()) if k.startswith("test_")]:
        with tempfile.TemporaryDirectory() as d:
            t(d)
    print("swedbank_hollow: ok")
