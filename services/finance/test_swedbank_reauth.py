"""swedbank_reauth with HTTP stubbed: the /auth body, and that a failed finish never touches the
live session file."""
import contextlib
import io
import json
import sys
import tempfile
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import swedbank_reauth as ra

sf = ra.sf
CODE, SID = "c0de-1234", "new-session-id"
CB = "https://dash.odinlake.net/eb-callback"


def acct(n, uid="u"):
    return {"uid": f"{uid}{n}", "product": "Privatkonto", "account_id": {"iban": f"SE00{n:04d}"}}


GOOD = {"session_id": SID, "accounts": [acct(1, "n"), acct(2, "n")],
        "access": {"valid_until": "2027-06-20T00:00:00Z"}}


class Env:
    """A temp secrets dir and a stubbed urlopen; .calls records (method, url, body)."""

    def __init__(self, d, reply):
        self.calls, self.reply = [], reply
        sf.SEC = Path(d)
        sf.token = lambda cfg: "JWT"
        (sf.SEC / "enablebanking.env").write_text(
            f"EB_APP_ID=x\nEB_API_BASE=https://api.test\nEB_REDIRECT_URI={CB}\n")
        self.live = sf.SEC / "enablebanking_session.json"
        self.live.write_text(json.dumps({"session_id": "old", "accounts": [acct(1), acct(2)],
                                         "created": 1, "aspsp": ra.ASPSP}))
        self.before = self.live.read_bytes()
        ra.state_file().write_text('{"state": "S"}')
        ra.urllib.request.urlopen = self.urlopen

    def urlopen(self, req, timeout=None):
        self.calls.append((req.get_method(), req.full_url, json.loads(req.data) if req.data else None))
        r = self.reply(req) if callable(self.reply) else self.reply
        if isinstance(r, Exception):
            raise r
        return io.BytesIO(json.dumps(r).encode())

    def run(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = ra.main(list(argv))
        for secret in (CODE, SID, "JWT"):
            assert secret not in out.getvalue(), out.getvalue()
        return rc, out.getvalue()


def test_start(d):
    e = Env(d, lambda q: {"url": "https://auth.test/x"} if q.data else {"aspsps": [
        {"name": "Swedbank Mastercard", "maximum_consent_validity": 1},
        {"name": "Swedbank", "maximum_consent_validity": 180 * 86400}]})
    rc, out = e.run("start")
    assert rc == 0 and out.startswith("https://auth.test/x\n"), out
    assert e.calls[0][:2] == ("GET", "https://api.test/aspsps?country=SE")
    method, url, body = e.calls[1]
    assert (method, url) == ("POST", "https://api.test/auth")
    left = datetime.fromisoformat(body.pop("access")["valid_until"]) - datetime.now(timezone.utc)
    assert timedelta(days=179, hours=23) < left < timedelta(days=180), left
    state = body.pop("state")
    assert body == {"aspsp": {"name": "Swedbank", "country": "SE"}, "redirect_url": CB,
                    "psu_type": "personal"}
    assert json.loads(ra.state_file().read_text())["state"] == state != "S"
    assert ra.state_file().stat().st_mode & 0o777 == 0o600
    assert e.live.read_bytes() == e.before


def test_finish_ok(d):
    for pasted in (CODE, f" {CODE}\n", f"{CB}?state=S&code={CODE}",
                   json.dumps({"code": CODE, "state": "S"})):
        e = Env(d, GOOD)
        rc, out = e.run("finish", pasted)
        assert rc == 0 and "2027-06-20" in out and "privatkonto-0001" in out, out
        assert "WARNING" not in out
        assert e.calls == [("POST", "https://api.test/sessions", {"code": CODE})]
        new = json.loads(e.live.read_text())
        assert sorted(new) == ["accounts", "aspsp", "created", "session_id"]
        assert new["session_id"] == SID and new["accounts"] == GOOD["accounts"]
        prev = e.live.with_name(e.live.name + ".prev")
        assert json.loads(prev.read_text()) == json.loads(e.before)
        assert {p.stat().st_mode & 0o777 for p in (e.live, prev)} == {0o600}


def test_finish_other_accounts(d):
    e = Env(d, {**GOOD, "accounts": [acct(1), acct(3)]})
    rc, out = e.run("finish", CODE)
    assert rc == 0 and "New: privatkonto-0003. Missing: privatkonto-0002." in out, out


def test_finish_failures_leave_the_old_file(d):
    http = urllib.error.HTTPError("u", 422, "x", {}, io.BytesIO(f'{{"code": "{CODE}"}}'.encode()))
    for reply, pasted, posts in (
            (http, CODE, 1),
            ({**GOOD, "accounts": []}, CODE, 1),
            ({**GOOD, "session_id": None}, CODE, 1),
            ({**GOOD, "accounts": [{**acct(1), "uid": None}]}, CODE, 1),
            (GOOD, f"{CB}?code={CODE}&state=other", 0),
            (GOOD, f"{CB}?error=access_denied&state=S", 0),
            (GOOD, '{"state": "S"}', 0),
            (GOOD, "", 0)):
        e = Env(d, reply)
        rc, out = e.run("finish", pasted)
        assert rc == 1 and "<3>" in out, (pasted, out)
        assert len(e.calls) == posts, (pasted, e.calls)
        assert e.live.read_bytes() == e.before, pasted
        assert not e.live.with_name(e.live.name + ".prev").exists(), pasted


if __name__ == "__main__":
    for t in (test_start, test_finish_ok, test_finish_other_accounts,
              test_finish_failures_leave_the_old_file):
        with tempfile.TemporaryDirectory() as d:
            t(d)
    print("swedbank_reauth: ok")
