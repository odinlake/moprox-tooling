"""errlog — make swallowed exceptions impossible to miss.

THE FAILURE THIS EXISTS TO PREVENT
  localnews' classifier scored ~1,200 posts as significance 0 across 21 days because a
  `except Exception: a = {...significance: 0...}` turned "the CLI is missing" into a plausible
  value. Nothing logged, unit green, data quietly wrong. The cost was three weeks.

  The same shape is everywhere a per-record loop does `except Exception: continue`. Skipping one
  corrupt line is correct; skipping ALL of them silently is indistinguishable from an empty file.

WHY `<3>` PREFIXES AND NOT logging.basicConfig
  Every guest ships journald to the fleet sink, and journald reads a `<N>` syslog-level prefix off
  stdout/stderr. So a bare print with `<3>` becomes a genuine PRIORITY=3 record — findable by
  `search_logs(priority=3)` across the whole estate, with no logging config, no handlers, and no
  dependency. Anything heavier would have to be configured per service to get the same result.

USE
    from errlog import err, Skips

    skips = Skips("parsing exercise json")          # per loop, per file
    for line in f:
        try: rows.append(json.loads(line))
        except Exception as exc: skips.add(exc); continue
    skips.report(total=len(lines))                  # err-level IF anything was skipped

    errlog.skip("parsing x", exc, total=len(rows))  # one-liner; total= is what reaches err level

    err("upload failed", exc)                       # one-off unexpected error
"""
import atexit
import os
import sys
import traceback

_TAG = os.path.basename(sys.argv[0]) or "python"


def _emit(level, msg):
    # <3>=err <4>=warning. journald strips the prefix and sets PRIORITY accordingly; a terminal
    # shows it verbatim, which is ugly but honest and only happens when run by hand.
    #
    # _TAG is the ENTRY POINT, so a context head that names its own file — 43 sites in 21 files at
    # 2ddab235, written for the case where the module is imported by some other process — prints
    # that name twice when the module IS argv[0]. Measured live: dashboard-update.service logged
    # `agent_stats.py: agent_stats.py: agent icon: skipped 1 of 15 unusable record(s) (...)` every
    # ~2 min on 2026-12-14 (logscan raised it as `novel-log-shape x38`), and skip()'s own docstring
    # below quotes that line with the name ONCE. Collapse the repeat here rather than editing 43
    # heads: when the module is imported the two names differ and BOTH are kept, which is the only
    # case where the head carries information. Nothing is dropped and no level moves.
    if msg.startswith(f"{_TAG}: "):
        msg = msg[len(_TAG) + 2:]
    print(f"<{level}>{_TAG}: {msg}", file=sys.stderr, flush=True)


def err(context, exc=None, *, trace=False):
    """An unexpected error. ALWAYS reaches the journal at err level."""
    detail = f": {type(exc).__name__}: {exc}" if exc is not None else ""
    if exc is not None:
        # Mark it, so that `errlog.err("doing Y", e); raise` reaching _excepthook below leaves ONE
        # err line, not two. Some exception types refuse attributes; then the hook may add a second
        # line, which is noisy but never silent.
        try:
            exc._errlog_reported = True
        except Exception:
            pass  # benign: the only cost is a possible duplicate err line from the hook
    _emit(3, f"{context}{detail}")
    if trace and exc is not None:
        for line in traceback.format_exception(type(exc), exc, exc.__traceback__):
            for sub in line.rstrip().splitlines():
                _emit(3, "  " + sub)


def warn(context, exc=None):
    """Expected-but-notable. Visible, but does not imply something is broken."""
    detail = f": {type(exc).__name__}: {exc}" if exc is not None else ""
    _emit(4, f"{context}{detail}")


def die(context, exc=None):
    """An unexpected condition this process cannot continue past: say it at err, then exit 1.

    `sys.exit("message")` is Python's idiom for exactly this and under systemd it is a trap. The
    message goes to stderr with no level prefix, and journald files an un-prefixed stderr line at
    PRIORITY=6 — so the ONE err-level record a dead unit leaves is systemd's own generic
    "Failed to start ...", and the sentence naming the cause is below the level any priority query
    looks at. Measured on claude-dev at 2026-09-10T04:50:06Z: localnews-distill exited with
    "every pending post (3/3) had a media timecode as its whole body — suspect the reader's body
    extraction, not the classifier" and the journal records that line at PRIORITY=6, one index
    before the PRIORITY=3 line that says nothing but the unit's name.

    So the only reason a fatal exit was quieter than a survivable one was that this module offered
    an idiom for the survivable case and none for the fatal one. It does now.

    The other way a unit dies, an UNCAUGHT exception, is the same pathology through a different
    door; _excepthook at the bottom of this module covers it for any entry point that imports
    errlog."""
    err(context, exc)
    sys.exit(1)


class Skips:
    """Counts records skipped in a loop and reports ONCE at the end.

    Per-record logging would drown a big file; reporting nothing is how corruption hides. So:
    aggregate, then speak up if anything was dropped — and shout if EVERYTHING was, because that
    is a broken input, not a stray bad line.

    Aggregating the COUNT but only the FIRST exception loses the other reasons entirely, and the
    reason is the only actionable half. Measured on claude-dev 2026-10-06: dashboard-update spent
    the day reporting `agent icon: skipped 3 of 9 unusable record(s) (first: FileNotFoundError:
    .../agents/bard/icon.svg)` every 2 minutes. THREE records failed for TWO distinct reasons and
    the line named one of them; the repair that ended it (private-data 81b3f85, 13:05:26Z) had to
    create bard/icon.svg AND burndown/icon.svg, and the journal never once said `burndown`. The
    digit was the whole evidence a second cause existed. So: dedupe reasons and name them, capped,
    with the remainder counted rather than dropped — still one line, still once per process."""

    NAMED = 3   # distinct reasons named per report; past this they are counted, never silently cut

    def __init__(self, context):
        self.context = context
        self.n = 0
        self.reasons = {}    # "Type: str(exc)" -> None, insertion-ordered, at most NAMED entries
        self.unnamed = 0     # records whose reason was new but arrived after the cap was reached
        self.total = None

    def add(self, exc=None, total=None):
        self.n += 1
        if exc is not None:
            k = f"{type(exc).__name__}: {exc}"
            if k not in self.reasons:
                # Bounded in memory as well as in text: a loop over a million corrupt lines must
                # not accumulate a million keys here just to print three of them.
                if len(self.reasons) < self.NAMED:
                    self.reasons[k] = None
                else:
                    self.unnamed += 1
        if total is not None:
            self.total = total

    def report(self, total=None):
        if not self.n:
            return False
        # Fall back to a denominator supplied per-record by add()/skip(). Without this, the only way
        # to reach the err branch below was an explicit report(total=...), which the skip() API has
        # no way to call — see the comment on skip().
        if total is None:
            total = self.total
        d = f" of {total}" if total else ""
        why = ""
        if self.reasons:
            rest = f"; +{self.unnamed} record(s) with further reasons" if self.unnamed else ""
            why = " (" + "; ".join(self.reasons) + rest + ")"
        if total and self.n >= total:
            err(f"{self.context}: ALL {self.n}{d} records unusable — treat the input as broken{why}")
        else:
            warn(f"{self.context}: skipped {self.n}{d} unusable record(s){why}")
        return True


# ---- one-line call sites -----------------------------------------------------------------------
# A per-loop Skips object is the tidiest API but needs a variable threaded through the loop, which
# makes retrofitting ~20 existing sites risky. skip() keys an aggregator by context string instead,
# so a swallow becomes a ONE-LINE change and the summary still arrives once, at exit.
_registry = {}


def skip(context, exc=None, *, total=None):
    """Record a skipped record. Reported once at process exit, never per-record.

    `total` is how many records the loop is iterating over, and it is the ONLY way a skip() site can
    reach the err-level "ALL n of n unusable" report above — _report_all() calls report() with no
    argument, so without a denominator every skip() site is pinned at warning however much of its
    input failed. That is the exact shape this module was written to prevent: measured 2026-10-06,
    agent_stats._icons() losing all 8 of 8 agent icons printed
    `<4>agent_stats.py: agent icon: skipped 8 unusable record(s)`, which with the digit masked is
    the same string as the live two-missing-icons warning the dashboard emits every 2 minutes.
    Optional, so the ~30 existing sites keep working unchanged and opt in one at a time."""
    s = _registry.get(context)
    if s is None:
        s = _registry[context] = Skips(context)
    s.add(exc, total)


@atexit.register
def _report_all():
    for s in _registry.values():
        s.report()


# ---- uncaught exceptions -----------------------------------------------------------------------
# A unit that dies of an uncaught exception has the same pathology die() documents: Python prints
# the traceback to stderr unprefixed, journald files every line at PRIORITY=6, and the one err row
# left is systemd's cause-free "Failed to start ...". Measured on claude-dev 2026-12-18T04:50:01Z:
# research-fetch.service died of `urllib.error.HTTPError: HTTP Error 429`, at PRIORITY=6. The same
# fault had been patched file by file four times (docwatch, polar_fetch, notifications/ingest,
# research_watch). So it is fixed once here: every unit whose entry point imports errlog gets ONE
# err line naming the cause, then the normal traceback and exit code, unchanged.
#
# Active only when stderr IS the journal, by systemd's documented test: JOURNAL_STREAM equals
# "<st_dev>:<st_ino>" of fd 2. Do NOT test only that the variable is set: agent sessions run under
# systemd units (moprox-dev@, moprox-axis, queue-*), so every CLI an agent runs by hand inherits
# it. A hand run, or a unit whose stderr is redirected elsewhere, prints exactly what it did before.
def _stderr_is_journal():
    want = os.environ.get("JOURNAL_STREAM")
    if not want:
        return False
    try:
        st = os.fstat(2)
    except OSError:
        return False  # no stderr at all: nothing to write to, so no hook
    return want == f"{st.st_dev}:{st.st_ino}"


_prev_excepthook = sys.excepthook


def _excepthook(etype, exc, tb):
    try:
        # Exception only: KeyboardInterrupt is not a fault, and SystemExit never reaches the hook,
        # so die() is unaffected. A marked exception was already reported by err().
        if issubclass(etype, Exception) and not getattr(exc, "_errlog_reported", False):
            where = ""
            frames = traceback.extract_tb(tb)
            if frames:
                f = frames[-1]
                where = f" ({os.path.basename(f.filename)}:{f.lineno} in {f.name})"
            # One line, capped: past the first newline the journal would lose the <3>.
            msg = " ".join(str(exc).split())
            if len(msg) > 300:
                msg = msg[:300] + "..."
            _emit(3, f"died of an uncaught exception: {etype.__name__}: {msg}{where}")
    except Exception:
        pass  # benign by design: a bug in this hook must never hide the traceback printed next
    _prev_excepthook(etype, exc, tb)


if _stderr_is_journal():
    sys.excepthook = _excepthook
