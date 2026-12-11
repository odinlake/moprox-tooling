#!/usr/bin/env python3
"""gsa.credentials: one refused token refresh is retried, two fail the caller.

    python3 services/lib/tests/test_gsa.py

The google modules are stubbed in sys.modules, so this needs no venv. Section 2 is the repo-wide
guard: no shipped file builds a bare service-account credential.
"""
import sys, types
from pathlib import Path

LIB = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LIB))
ok = []


def check(name, cond):
    assert cond, name
    ok.append(name)


class RefreshError(Exception):
    pass


class BaseCreds:
    """Stands in for google.oauth2.service_account.Credentials."""
    failures, exc = 0, RefreshError

    def __init__(self, keyfile, scopes, subject):
        self.keyfile, self.scopes, self.subject, self.calls = keyfile, scopes, subject, 0

    @classmethod
    def from_service_account_file(cls, keyfile, scopes=None, subject=None):
        return cls(keyfile, scopes, subject)

    def refresh(self, request):
        self.calls += 1
        if self.calls <= self.failures:
            raise self.exc("unauthorized_client: Client is unauthorized to retrieve access tokens")
        self.token = "tok"


for name in ("google", "google.auth", "google.oauth2"):
    sys.modules[name] = types.ModuleType(name)
sys.modules["google.auth.exceptions"] = types.SimpleNamespace(RefreshError=RefreshError)
sys.modules["google.oauth2.service_account"] = sys.modules["google.oauth2"].service_account = \
    types.SimpleNamespace(Credentials=BaseCreds)

import errlog  # noqa: E402
import gsa     # noqa: E402

warned, slept = [], []
errlog.warn = lambda context, exc=None: warned.append(context)
gsa.time.sleep = slept.append


def creds(failures, exc=RefreshError, **kw):
    BaseCreds.failures, BaseCreds.exc = failures, exc
    return gsa.credentials("key.json", ["scope"], "who@example.org", **kw)


# 1. the four properties
cr = creds(0)
check("built from the keyfile with scopes and subject",
      (cr.keyfile, cr.scopes, cr.subject) == ("key.json", ["scope"], "who@example.org"))
check("is a subclass of the library's Credentials", isinstance(cr, BaseCreds) and type(cr) is not BaseCreds)
cr.refresh("req")
check("refresh that works is called once, silently", cr.calls == 1 and not warned and not slept)

cr = creds(1, wait=0)
cr.refresh("req")
check("one refused refresh is retried and the run goes on", cr.calls == 2 and cr.token == "tok")
check("the retry is logged once, at warning",
      len(warned) == 1 and "token refresh refused, retrying once in 0 s" in warned[0])
check("it waits `wait` before the retry", slept == [0])

cr = creds(1)
cr.refresh("req")
check("default wait is 1 s", slept[-1] == 1.0)

cr = creds(2, wait=0)
try:
    cr.refresh("req")
    raised = False
except RefreshError:
    raised = True
check("two refused refreshes still raise, after exactly one retry", raised and cr.calls == 2)

n = len(warned)
cr = creds(1, exc=ValueError, wait=0)
try:
    cr.refresh("req")
    raised = False
except ValueError:
    raised = True
check("other errors are not retried", raised and cr.calls == 1 and len(warned) == n)

# 2. every shipped file that builds an SA credential goes through gsa
REPO = LIB.parents[1]
bare = [str(p.relative_to(REPO)) for p in (REPO / "services").rglob("*.py")
        if "from_service_account_file" in p.read_text(errors="replace")
        and p.name not in ("gsa.py", "test_gsa.py")]
check("no file builds a bare service-account credential: %s" % bare, not bare)

print("ok: %d checks" % len(ok))
