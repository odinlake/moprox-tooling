"""swedbank_fetch's expiry issue with HTTP stubbed: one POST per consent, and a failed POST costs
neither the run nor the next attempt."""
import contextlib
import io
import json
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import swedbank_fetch as sf


def until(days):
    return (date.today() + timedelta(days=days)).isoformat() + "T00:00:00Z"


class Env:
    """main() against temp dirs: one account with nothing stored, a stubbed bank and
    issue board."""

    def __init__(self, d):
        d = Path(d)
        self.posts, self.fail = [], None
        sf.SEC, sf.OUTDIR, sf.DERIVED = d, d / "out", d / "swedbank.json"
        sf.env = lambda: {}
        sf.token = lambda cfg: "JWT"
        sf.api = lambda *a, **k: {"status": "AUTHORIZED", "access": {"valid_until": self.valid},
                                    "transactions": []}
        sf.derive = lambda *a: {"n_txns": 0, "period": {"from": None, "to": None}}
        sf.urllib.request.urlopen = self.urlopen
        (d / "enablebanking_session.json").write_text(json.dumps({"session_id": "s", "accounts": [
            {"uid": "a", "product": "a", "account_id": {"iban": "SE0001"}}]}))
        self.state = d / "enablebanking_expiry_issue.json"
        self.derived = sf.DERIVED

    def urlopen(self, req, timeout=None):
        assert req.full_url == sf.ISSUES_API and timeout == 20
        self.posts.append(json.loads(req.data))
        if self.fail:
            raise self.fail
        return io.BytesIO(json.dumps({"issue": {"id": f"i-{len(self.posts)}"}}).encode())

    def run(self, valid, *argv):
        self.valid, sys.argv = valid, ["swedbank_fetch.py", *argv]
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            assert sf.main() == 0, out.getvalue()
        return out.getvalue()


def test_once_per_consent(d):
    e = Env(d)
    e.run(until(21))
    e.run(until(20), "--dry")
    assert not e.posts and not e.state.exists()
    out = e.run(until(20))
    assert len(e.posts) == 1 and "i-1" in out, out
    p = e.posts[0]
    assert p["owner"] == "planner" and until(20)[:10] in p["title"] and "(20 days)" in p["title"], p
    st = json.loads(e.state.read_text())
    assert st["valid_until"] == until(20) and st["issue"] == "i-1" and st["filed"], st
    e.run(until(20))
    assert len(e.posts) == 1
    e.run(until(19))                             # another valid_until is another consent
    assert len(e.posts) == 2 and json.loads(e.state.read_text())["issue"] == "i-2"


def test_failed_post_is_retried(d):
    e = Env(d)
    e.fail = OSError("board down")
    out = e.run(until(20))
    assert len(e.posts) == 1 and not e.state.exists()
    assert out.count("could not file the expiry issue") == 1, out
    e.fail = None
    e.run(until(20))
    assert len(e.posts) == 2 and e.state.exists()


def test_torn_state_still_files(d):
    e = Env(d)
    e.state.write_text("{")
    e.run(until(20))
    assert len(e.posts) == 1 and json.loads(e.state.read_text())["issue"] == "i-1"


def test_unreadable_valid_until_still_fetches(d):
    """A valid_until the parser cannot read is the same ignorance as none at all, so it costs the
    same: an err naming the value, no issue (no `left` to put in one), and the fetch still runs."""
    e = Env(d)
    out = e.run("21 March 2027")                 # the bank wording it in prose, not ISO
    assert "<3>" in out and "'21 March 2027', which is not a date" in out, out
    assert not e.posts and not e.state.exists(), e.posts
    assert "fetched" in out and e.derived.exists(), out


def test_no_valid_until_still_fetches(d):
    """The sibling arm, pinned: absent and unreadable must end the same way."""
    e = Env(d)
    out = e.run("")
    assert "<3>" in out and "carries no valid_until" in out, out
    assert not e.posts and "fetched" in out and e.derived.exists(), out


if __name__ == "__main__":
    for t in (test_once_per_consent, test_failed_post_is_retried, test_torn_state_still_files,
              test_unreadable_valid_until_still_fetches, test_no_valid_until_still_fetches):
        with tempfile.TemporaryDirectory() as d:
            t(d)
    print("swedbank_expiry_issue: ok")
