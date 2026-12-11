"""gsa — the delegated Google service-account credential, with ONE retry on a refused token refresh.

    import gsa
    creds = gsa.credentials(KEYF, SCOPES, SUBJECT)
    svc = build("drive", "v3", credentials=creds, cache_discovery=False)

Google's token endpoint now and then answers a VALID delegated refresh with
`RefreshError: unauthorized_client`; the next attempt works. With a bare credential that refusal
surfaces from the lazy refresh inside the first .execute(), so a oneshot died before doing any work:
seven unit failures 2026-10-15..12-10 across calalert, docwatch and dexwatch (i-20261211-222609).

The credential returned here is a subclass whose refresh() tries once more after `wait` seconds, so
EVERY refresh is covered, including the one after the 1 h token expires in a long run. Only the
token fetch is retried, never an API call (a write must not run twice); only RefreshError, and only
once: a second refusal is raised, so a real key or delegation fault still fails the caller.

google is imported inside credentials(), so importing this module needs no venv.
"""
import time

import errlog

_cls = None


def _retrying_class():
    global _cls
    if _cls is None:
        from google.auth.exceptions import RefreshError
        from google.oauth2 import service_account

        class RetryingCredentials(service_account.Credentials):
            _gsa_wait = 1.0

            def refresh(self, request):
                try:
                    super().refresh(request)
                except RefreshError as exc:
                    # errlog prefixes the script's name, so the journal row names the unit.
                    errlog.warn("service-account token refresh refused, retrying once in %g s"
                                % self._gsa_wait, exc)
                    time.sleep(self._gsa_wait)
                    super().refresh(request)

        _cls = RetryingCredentials
    return _cls


def credentials(keyfile, scopes, subject, wait=1.0):
    """Service-account credentials for `subject` (domain-wide delegation) that retry a refused
    token refresh once after `wait` seconds."""
    creds = _retrying_class().from_service_account_file(keyfile, scopes=scopes, subject=subject)
    creds._gsa_wait = wait
    return creds
