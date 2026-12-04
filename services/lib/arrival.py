"""stored_at(): the one arrival clock every archive lane stamps into its records.

THE CONVENTION (issue i-20261204-150959, decided 2026-12-04). A record's `stored_at` is the instant
it FIRST entered the archive: UTC, explicit offset, whole seconds (`2026-12-04T15:30:00+00:00`),
carried over unchanged when the record is rewritten, and ABSENT when the first arrival is not
known. Never host-local, never naive, never restamped.

Why it lives here and not in each fetcher. technogym_fetch got this function on 2026-12-04
(84ec1261) with a docstring calling it "the same field" as the one polar_fetch.store_raw had
written since 2026-08-27. It was not: polar wrote `time.strftime("%Y-%m-%dT%H:%M:%S")`, the host's
UK local clock with no offset, and restamped it on every re-store. Two copies of the rule diverged
within a day; comparing the pair raised TypeError (naive vs aware). Both fetchers now call this.

Stored values written before the convention:
- polar/incoming: the 68 naive values (2026-08-28..11-24) were read as Europe/London and rewritten
  as UTC by services/forward/polar_stored_at_convert.py. The 41 older records have no field.
- polar/incoming/exercise_5ebbBM6B.json is the ONE stored value that is a LAST-store stamp, not a
  first arrival: it was re-stored through the 2026-09-07 credential outage and reads
  2026-09-07T19:00:03+00:00 against an upload at 13:00:41Z. Its true first store (about 13:05Z)
  is in no revision of the file, so it was zone-converted like the others and not reconstructed.
"""
import json
from datetime import datetime, timezone

import errlog


def stored_at(dest, now=None):
    """The value to write as `stored_at` into the record about to be stored at `dest` (a Path), or
    None when the key must be left out.

    - `dest` does not exist: this is the first arrival; returns now, UTC, `+00:00`, whole seconds.
    - `dest` exists: a rewrite (a retry, a backfill). Returns whatever the existing copy carries,
      so the arrival is not moved; None if it carries none, because stamping a pre-field record
      "now" would date an old arrival to the rewrite.
    - `dest` exists but cannot be read: None, reported at err. No guess.
    """
    if dest.exists():
        try:
            return json.loads(dest.read_text()).get("stored_at")
        except Exception as exc:
            # The old copy is unreadable and is about to be replaced by a good one; its arrival
            # instant is lost with it. Say so, and leave the field absent rather than guess.
            errlog.err(f"stored_at: {dest} exists but is unreadable — rewriting it without a "
                       f"stored_at, since its first arrival can no longer be established", exc)
            return None
    return (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")
