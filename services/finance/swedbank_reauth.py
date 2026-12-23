#!/usr/bin/env python3
"""swedbank_reauth.py — renew the Swedbank consent (Enable Banking), which lapses every 180 days.

RUNBOOK ("renew Swedbank"). Only the operator can approve, with BankID; the rest is this file:

  1. /opt/moprox-tooling/services/finance/swedbank_reauth.py start
     prints a link. Give it to him in the chat.
  2. He approves with BankID. The last page (dash.odinlake.net/eb-callback) shows a code with a copy
     button; he pastes it back.
  3. /opt/moprox-tooling/services/finance/swedbank_reauth.py finish '<what he pasted>'
     AT ONCE: the code is single use and short lived. Quote it, since a pasted URL contains &.
     A bare code, the whole callback URL and the JSON shown on the page all work.
  4. sudo systemctl start swedbank-fetch.service
     Expect all 7 accounts fetched and finance/swedbank.json restamped.
  5. Record the new expiry date in moprox-memory/swedbank-lane-consent-only.md and close the
     operator's issue.

If finish fails, the old session file is untouched; the code may be spent, so go back to step 1.
The code, the session id and the JWT are never printed.
API: https://enablebanking.com/docs/api/reference/ (GET /aspsps, POST /auth, POST /sessions).
"""
import json
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import swedbank_fetch as sf                      # also puts services/lib on the path
import errlog

ASPSP = {"name": "Swedbank", "country": "SE"}
# valid_until may not exceed the API's own now + maximum_consent_validity: allow for clock skew.
MARGIN = timedelta(minutes=5)


class Failed(Exception):
    """Renewal cannot go on; the message is safe to print."""


def session_file():
    return sf.SEC / "enablebanking_session.json"


def state_file():
    return sf.SEC / "enablebanking_reauth_state.json"


def post(cfg, tok, path, body):
    """One POST, not retried: an authorisation code is single use."""
    req = urllib.request.Request(
        cfg["EB_API_BASE"].rstrip("/") + path, data=json.dumps(body).encode(), method="POST",
        headers={"Authorization": "Bearer " + tok, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=sf.TIMEOUT) as r:
        return json.loads(r.read().decode())


def write_private(path, obj):
    """Atomic, and 0600 from the first byte."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)                  # a leftover would keep its own mode
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def start():
    cfg = sf.env()
    tok = sf.token(cfg)
    banks = sf.api(cfg, tok, "/aspsps", country=ASPSP["country"]).get("aspsps") or []
    bank = next((b for b in banks if b.get("name") == ASPSP["name"]), None)
    if not bank:
        raise Failed("Enable Banking no longer lists a bank named Swedbank in SE")
    until = (datetime.now(timezone.utc)
             + timedelta(seconds=bank["maximum_consent_validity"]) - MARGIN)
    state = secrets.token_urlsafe(24)
    r = post(cfg, tok, "/auth", {"access": {"valid_until": until.isoformat()}, "aspsp": ASPSP,
                                 "state": state, "redirect_url": cfg["EB_REDIRECT_URI"],
                                 "psu_type": "personal"})
    if not r.get("url"):
        raise Failed("POST /auth answered without a url")
    write_private(state_file(), {"state": state, "created": int(time.time())})
    print(r["url"])
    print(f"Asks for consent until {until.date()}. After the BankID approval, at once: "
          f"swedbank_reauth.py finish '<code, or the whole callback URL>'")


def parse(pasted):
    """(code, state or None) from a bare code, the callback URL, or the callback page's JSON."""
    s = pasted.strip().strip("'\"`").strip()
    if s.startswith("{"):
        try:
            d = json.loads(s)
        except ValueError:
            raise Failed("the pasted text looks like JSON but does not parse") from None
    elif "?" in s or "code=" in s:
        d = dict(urllib.parse.parse_qsl(s.split("?", 1)[-1].split("#", 1)[0]))
    else:
        d = {"code": s}
    if d.get("error"):
        raise Failed(f"the bank returned an error instead of a code: {d['error']} "
                     f"{d.get('error_description') or ''}".rstrip())
    code = d.get("code")
    if not isinstance(code, str) or not re.fullmatch(r"[^\s/<>]+", code):
        raise Failed("no authorisation code in the pasted text")
    return code, d.get("state")


def finish(pasted):
    code, state = parse(pasted)
    if state is not None:
        try:
            want = json.loads(state_file().read_text())["state"]
        except FileNotFoundError:
            raise Failed("no saved state to check against: run start first") from None
        if state != want:
            raise Failed("state mismatch: this is not the answer to the latest start")
    # Everything that can fail locally comes before the POST, which spends the code.
    old_text = session_file().read_text() if session_file().exists() else None
    old = {sf.slug(a) for a in json.loads(old_text)["accounts"]} if old_text else set()
    cfg = sf.env()
    r = post(cfg, sf.token(cfg), "/sessions", {"code": code})

    accounts = r.get("accounts") or []
    if not r.get("session_id") or not accounts:
        raise Failed(f"the new session is unusable (session id: {bool(r.get('session_id'))}, "
                     f"accounts: {len(accounts)})")
    if not all(a.get("uid") for a in accounts):
        raise Failed("the new session has an account without a uid, which the fetcher needs")
    new = {sf.slug(a) for a in accounts}

    if old_text is not None:
        write_private(session_file().with_name(session_file().name + ".prev"), json.loads(old_text))
    write_private(session_file(), {"session_id": r["session_id"], "accounts": accounts,
                                   "created": int(time.time()), "aspsp": ASPSP})
    state_file().unlink(missing_ok=True)

    print(f"New session installed. valid_until: "
          f"{(r.get('access') or {}).get('valid_until') or 'not given by the API'}")
    print(f"{len(new)} accounts: {', '.join(sorted(new))}")
    if new != old:
        print(f"WARNING: accounts differ from the old session. "
              f"New: {', '.join(sorted(new - old)) or 'none'}. "
              f"Missing: {', '.join(sorted(old - new)) or 'none'}.")
    print("Next: sudo systemctl start swedbank-fetch.service")


def main(argv):
    if argv == ["start"]:
        step, args = start, ()
    elif len(argv) == 2 and argv[0] == "finish":
        step, args = finish, (argv[1],)
    else:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        step(*args)
    except Failed as e:
        errlog.err(f"swedbank {argv[0]}: {e}")
        return 1
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")[:500]
        if args:
            body = body.replace(parse(args[0])[0], "<code>")
        errlog.err(f"swedbank {argv[0]}: Enable Banking answered HTTP {e.code}: {body}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
