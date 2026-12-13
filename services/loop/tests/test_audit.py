#!/usr/bin/env python3
"""The audit gate's fail-closed property, exercised over every way a refuter can die.

    python3 services/loop/tests/test_audit.py

No agent is spawned: `subprocess.run` is replaced so each of refute()'s failure paths can be driven
deterministically, and log_usage is stubbed so nothing reaches the shared usage ledger.

What this pins is the fix for analyst cycle 378 (moprox-memory/audit-lens-failure-scores-as-approval).
refute() had exactly one non-None return — the objection — and returned None on FOUR distinct
failure paths as well: timeout, non-zero exit, no JSON verdict, unparseable verdict. adversarial()
tested only `if d:`, so a skeptic that died was scored identically to a skeptic that looked and let
the claim stand. The gate failed OPEN, and hardest on the hardest claims, since the refuter doing
the most reading is the one that hits REFUTE_MAX_S. Measured 2026-08-08..09-06: 8 of 248 audited
cycles logged only one of their two refuter runs; 6 were published as accepted estate facts.

So the property under test is not "a dead lens is reported" — it was always reported, by warn().
It is that a dead lens **blocks**: adversarial() must return a non-empty objection list, which is
what makes the caller record the claim as `disputed` instead of publishing it.
"""
import json, os, subprocess, sys, tempfile
from pathlib import Path

os.environ["LOOP_ADVERSARIAL"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import loop

tmp = Path(tempfile.mkdtemp(prefix="audit-"))
loop.OBJECTIONS = tmp / "objections"
loop.log_usage = lambda *a, **k: None
loop.TRANSCRIPTS = tmp / "transcripts"     # never the real session dir
loop.TRANSCRIPTS.mkdir()
loop.LENSES = [("check", "does the verifier test the claim"), ("claim", "does the claim overrun")]

passed = failed = 0
def check(label, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"PASS  {label}" + (f" [{detail}]" if detail else ""))
    else:
        failed += 1
        print(f"FAIL  {label}" + (f" [{detail}]" if detail else ""))

class Done:
    def __init__(self, rc, stdout, stderr=""):
        self.returncode, self.stdout, self.stderr = rc, stdout, stderr

def envelope(verdict_text):
    return json.dumps({"result": verdict_text, "usage": {}, "total_cost_usd": 0.0})

def verdict(refuted, defect=""):
    return envelope("I read the thing.\n" + json.dumps({"refuted": refuted, "defect": defect}))

def with_run(fn):
    """Run adversarial() with subprocess.run replaced by fn. -> the objection list."""
    real = subprocess.run
    subprocess.run = fn
    try:
        return loop.adversarial({"claim": "c", "why": "w", "verify": "v", "expect": "e"},
                                "evidence", "analyst", cyc=0)
    finally:
        subprocess.run = real

PROP_DEAD = [
    ("timeout",
     lambda *a, **k: (_ for _ in ()).throw(subprocess.TimeoutExpired(cmd="claude", timeout=420)),
     "timed out"),
    ("non-zero exit",
     lambda *a, **k: Done(1, "", "Invalid API key · Please run /login"),
     "exited 1"),
    ("no JSON verdict",
     lambda *a, **k: Done(0, envelope("I could not decide, sorry.")),
     "no JSON verdict"),
    ("unparseable verdict",
     lambda *a, **k: Done(0, envelope("here you go: {refuted: yes,}")),
     "not valid JSON"),
]

print("--- every failure path blocks -------------------------------------------")
for label, fn, symptom in PROP_DEAD:
    objs = with_run(fn)
    check(f"{label}: blocks", len(objs) == 2, f"{len(objs)} objection(s)")
    # `objs and` on purpose: all() over [] is True, so without it these two would pass vacuously
    # against the very code they exist to catch — the pre-fix gate returns exactly [].
    check(f"{label}: says the lens did not complete",
          bool(objs) and all("LENS DID NOT COMPLETE" in o for o in objs))
    check(f"{label}: names the symptom {symptom!r}",
          bool(objs) and all(symptom in o for o in objs),
          (objs[0][:110] if objs else "none"))

print("\n--- a lens that dies is NOT scored as a lens that approved ---------------")
# The exact confusion of cycle 378: one lens dies, the other looks and approves. Before the fix
# both produced None and the claim published as "audited by two independent skeptics".
# The first lens dies on EVERY attempt (LENS_TRIES retries a silent death), so what is pinned here
# is the final verdict of a lens that never completed, not the first timeout.
calls = {"n": 0}
def one_dies(*a, **k):
    calls["n"] += 1
    if calls["n"] <= loop.LENS_TRIES:
        raise subprocess.TimeoutExpired(cmd="claude", timeout=420)
    return Done(0, verdict(False))
objs = with_run(one_dies)
check("one dead + one approving is not a clean audit", len(objs) == 1, f"{len(objs)} objection(s)")
check("and the surviving lens is not the one blocking",
      bool(objs) and objs[0].startswith("[check]"), objs[0][:60] if objs else "none")

print("\n--- a silent death is retried; a death that SPOKE is final ---------------")
# Analyst cycle 609. Failing closed on a dead lens is right, but the stated cost ("one re-proposal,
# cheap") is a whole cycle, and in 5 of the 27 death cycles in the analyst archive (c402 c416 c550
# c600 c602) both lenses died, so the claim was blocked with zero readable criticism to answer.
# A lens that produced no words refuted nothing and endorsed nothing, so re-running it is a re-run.
# A lens that DID speak and could not be parsed is final: retrying risks publishing an approval
# over an unread refutation, which is the a01ce81 fail-open again.
calls = {"n": 0}
def dies_then_approves(*a, **k):
    calls["n"] += 1
    if calls["n"] == 1:          # first lens, first attempt: timeout, no reply
        raise subprocess.TimeoutExpired(cmd="claude", timeout=420)
    return Done(0, verdict(False))
objs = with_run(dies_then_approves)
check("a silent death retried into an approval is a clean audit", objs == [],
      f"{len(objs)} objection(s), {calls['n']} refuter runs")
check("and the retry cost exactly one extra run", calls["n"] == 3, f"{calls['n']} runs")

calls = {"n": 0}
def speaks_then_approves(*a, **k):
    calls["n"] += 1
    if calls["n"] == 1:          # unparseable, but the skeptic left words behind
        return Done(0, envelope("I read it and I object: {refuted: yes,}"))
    return Done(0, verdict(False))
objs = with_run(speaks_then_approves)
check("a death that spoke is NOT retried away", len(objs) == 1, f"{len(objs)} objection(s)")
check("and it is the lens that spoke which blocks",
      bool(objs) and objs[0].startswith("[check]") and "LENS DID NOT COMPLETE" in objs[0],
      objs[0][:70] if objs else "none")
check("and no retry was spent on it", calls["n"] == 2, f"{calls['n']} runs")

calls = {"n": 0}
def retry_speaks(*a, **k):
    calls["n"] += 1
    if calls["n"] == 1:
        raise subprocess.TimeoutExpired(cmd="claude", timeout=420)
    if calls["n"] == 2:          # the retry delivers the refutation the timeout never did
        return Done(0, verdict(True, "the join drops 28 of 108"))
    return Done(0, verdict(False))
objs = with_run(retry_speaks)
check("a retry that refutes is the verdict that counts",
      objs == ["[check] the join drops 28 of 108"], objs[0][:70] if objs else "none")

calls = {"n": 0}
def auth_dead(*a, **k):
    calls["n"] += 1
    return Done(1, "", "Invalid API key · Please run /login")
objs = with_run(auth_dead)
check("a dead credential is silent but not retried", calls["n"] == 2, f"{calls['n']} runs")
check("and still blocks both lenses",
      len(objs) == 2 and all("LENS DID NOT COMPLETE" in o for o in objs), f"{len(objs)}")

print("\n--- the two verdict paths still behave ----------------------------------")
objs = with_run(lambda *a, **k: Done(0, verdict(False)))
check("both lenses approve -> published", objs == [], f"{len(objs)} objection(s)")

objs = with_run(lambda *a, **k: Done(0, verdict(True, "the expect string cannot fail")))
check("both lenses refute -> disputed", len(objs) == 2, f"{len(objs)} objection(s)")
check("and a real defect is not dressed as a dead lens",
      all("LENS DID NOT COMPLETE" not in o for o in objs))
check("objections are archived verbatim",
      sorted(p.name for p in (tmp / "objections").glob("c0-*.txt")) != [],
      ", ".join(sorted(p.name for p in (tmp / "objections").glob("c0-*.txt"))))

print("\n--- a brace in the refuter's OWN sentence is not a dead lens -------------")
# Analyst cycle 419. The verdict was sliced out with rfind("{")..rfind("}"), which is not
# brace-balanced: a defect sentence containing `{0,61}` or `interface{}` moved the opening brace
# INSIDE the verdict and the slice never parsed. Fail-closed (a01ce81) then turned that into an
# objection, so a skeptic writing a set literal disputed a claim it may have been letting stand.
# All six lens-deaths in the analyst ledger (c402 x2, c409, c415, c416 x2) carry that signature,
# and 0 of the 264 objections that DID survive contain a brace, against 19.2 expected from the
# brace rate of the same agent's unparsed text.
objs = with_run(lambda *a, **k: Done(0, verdict(True, "MAXOFF lands in {0,61} by construction")))
check("a braced defect is still a defect", len(objs) == 2, f"{len(objs)} objection(s)")
check("and is not reported as a dead lens",
      bool(objs) and all("LENS DID NOT COMPLETE" not in o for o in objs),
      objs[0][:110] if objs else "none")
check("and the brace survives into the objection",
      bool(objs) and all("{0,61}" in o for o in objs))
objs = with_run(lambda *a, **k: Done(0, verdict(False, "the set {0,61} is fine as written")))
check("a braced NON-refutation still publishes", objs == [], f"{len(objs)} objection(s)")
objs = with_run(lambda *a, **k: Done(0, envelope(
    'trailing prose {not json}\n{"refuted": true, "defect": "d"}\nand more prose {x}')))
check("the verdict is found under prose braces on both sides",
      objs == ["[check] d", "[claim] d"],   # not just len==2: a dead lens objects twice as well
      objs[0][:110] if objs else "none")

print("\n--- the two fail-open paths a01ce81 missed -------------------------------")
# Analyst cycle 420, answering the [claim] objection to c419. a01ce81 enumerated four ways a
# refuter dies (timeout, non-zero exit, no JSON verdict, unparseable verdict) and made all four
# block. Two more survived it, because on both the parse SUCCEEDS and the fault is in which object
# got parsed — so no exception fired and refute() returned None, the value that means "this lens
# looked and found nothing". Both were closed as a side effect of b90d40d, neither was measured.
objs = with_run(lambda *a, **k: Done(0, envelope(
    '{"verdict": "not refuted", "why": "it survives my lens"}')))
check("a verdict object with no 'refuted' key blocks",     # pre-b90d40d: json.loads fine,
      len(objs) == 2 and all("LENS DID NOT COMPLETE" in o for o in objs),   # .get() -> None -> pass
      objs[0][:110] if objs else "none")
objs = with_run(lambda *a, **k: Done(0, envelope(
    '{"refuted": true, "defect": "the join drops 28 of 108"}\n{"note": "I ran out of budget"}')))
check("a refutation followed by a trailing JSON note is not lost",
      objs == ["[check] the join drops 28 of 108", "[claim] the join drops 28 of 108"],
      objs[0][:110] if objs else "none")           # pre-b90d40d: read the note, returned None

print("\n--- a verdict missing its last character is not a dead lens --------------")
# Analyst cycle 603. Every parse death whose reply the archive had kept by then (c440-check, c550-claim,
# c571-claim, c601-check, c602-claim) is a COMPLETE refutation whose final `"` or `}` the skeptic
# dropped; all five were recorded as "not audited on this lens — re-propose it unchanged", which is
# the opposite of what happened. The exact shapes, verbatim from those replies:
UNCLOSED = [
    # closing quote omitted, so the final brace sits inside the string (c440/c550/c601/c602)
    ('{"refuted": true, "defect": "the join drops 28 of 108.}', "the join drops 28 of 108."),
    # cut off after the closing quote, no object brace (c571-claim)
    ('{"refuted": true, "defect": "the join drops 28 of 108."', "the join drops 28 of 108."),
    # cut off inside the string
    ('{"refuted": true, "defect": "the join drops 28 of 108.', "the join drops 28 of 108."),
]
for raw, want in UNCLOSED:
    objs = with_run(lambda *a, **k: Done(0, envelope("I read it.\n\n" + raw)))
    check(f"recovered: {raw[-12:]!r}", objs == [f"[check] {want}", f"[claim] {want}"],
          objs[0][:80] if objs else "none")
# and the recovery must not invent a refutation out of a survival
objs = with_run(lambda *a, **k: Done(0, envelope('{"refuted": false, "defect": "}')))
check("an unclosed NON-refutation still publishes", objs == [], f"{len(objs)} objection(s)")
# a reply with no verdict at all must stay dead — closers cannot manufacture one
objs = with_run(lambda *a, **k: Done(0, envelope("I could not decide. Maybe {later}.")))
check("closers do not manufacture a verdict",
      len(objs) == 2 and all("LENS DID NOT COMPLETE" in o for o in objs),
      objs[0][:110] if objs else "none")
# the diagnostic names the verdict's own failure, not the leftmost brace in the reply (c601-check
# reported `line 10 column 46`, which was `{lens[0]}` inside a quoted git diff on line 10)
try:
    loop._verdict('a diff line with {lens[0]} in it\n{"refuted" true, "defect": "d"}')
    check("diagnostic points at the verdict", False, "parsed")
except loop.LensFailed as exc:
    # the verdict's own fault is a missing colon; the prose brace's would be "property name"
    check("diagnostic points at the verdict, not the first brace in the prose",
          "':' delimiter" in str(exc), str(exc)[:90])

print("\n--- bare quotes inside the defect; no fallback to an earlier object ------")
# c681-claim and c1007-claim: complete, closed verdicts whose defect quotes something with
# unescaped `"`. Synthetic shapes only — the real replies quote private data.
BARE = '{"refuted": true, "defect": "the "x" is wrong."}'
for label, raw, want in [
    ("bare inner quotes", BARE, 'the "x" is wrong.'),
    ("bare inner quotes, then a closing code fence", BARE + "\n```", 'the "x" is wrong.'),
    ("bare inner quotes and a brace",
     '{"refuted": true, "defect": "set {0,61} and "x" wrong."}', 'set {0,61} and "x" wrong.'),
    ("properly escaped quotes are untouched",
     '{"refuted": true, "defect": "a \\"b\\" c."}', 'a "b" c.'),
]:
    try:
        v = loop._verdict("I read it.\n\n" + raw)
        check(label, v == {"refuted": True, "defect": want}, repr(v)[:90])
    except loop.LensFailed as exc:
        check(label, False, str(exc)[:90])
objs = with_run(lambda *a, **k: Done(0, envelope("I read it.\n\n" + BARE)))
check("bare inner quotes: the refutation is published as an objection",
      objs == ['[check] the "x" is wrong.', '[claim] the "x" is wrong.'],
      objs[0][:80] if objs else "none")
objs = with_run(lambda *a, **k: Done(0, envelope(
    '{"refuted": false, "defect": "it "survives" fine."}')))
check("bare quotes in a NON-refutation do not invent one", objs == [], f"{len(objs)} objection(s)")
ECHO = 'Format {"refuted": false, "defect": ""} ok.\n'
MIXED = '{"refuted": true, "defect": "a \\"b\\" and "c"."}'
for label, raw in [
    ("mixed escaping stays dead", MIXED),
    ("mixed escaping after an echoed format is dead, NOT refuted=false", ECHO + MIXED),
    ("a broken verdict after an echoed format is dead, NOT refuted=false",
     ECHO + '{"refuted" true, "defect": "d"}'),
]:
    try:
        v = loop._verdict(raw)
        check(label, False, repr(v)[:90])
    except loop.LensFailed as exc:
        check(label, "not valid JSON" in str(exc), str(exc)[:90])
v = loop._verdict(ECHO + BARE)
check("an echoed format before a bare-quoted refutation reads the refutation",
      v == {"refuted": True, "defect": 'the "x" is wrong.'}, repr(v)[:90])
objs = with_run(lambda *a, **k: Done(0, envelope(ECHO + MIXED)))
check("...and through refute(): both lenses block, nothing publishes",
      len(objs) == 2 and all("LENS DID NOT COMPLETE" in o for o in objs),
      objs[0][:110] if objs else "none")

print("\n--- against the real archived dead-lens replies --------------------------")
ARCHIVE = Path.home() / ".local/share/moprox/loop/analyst/objections"
replies = sorted(ARCHIVE.glob("*-reply.txt")) if ARCHIVE.is_dir() else []
if not replies:
    print("SKIP  no reply archive on this host")
else:
    for p in replies:
        try:
            v = loop._verdict(p.read_text())
        except loop.LensFailed as exc:
            check(f"{p.name}: verdict recovered", False, str(exc)[:80])
        else:
            d = str(v.get("defect", "")).strip()
            check(f"{p.name}: verdict recovered",
                  v.get("refuted") is True and d.endswith("."),
                  f"refuted={v.get('refuted')} defect={len(d)}ch")

print("\n--- a dead lens keeps the reply that killed it ---------------------------")
# The lens-death objection says only that the parse failed. Without the reply beside it, a model
# that wrote a malformed verdict cannot be told from a parser that mangled a well-formed one, which
# is exactly why c418/c419 had to argue that distinction from brace rates instead of reading it.
with_run(lambda *a, **k: Done(0, envelope("no verdict here, just prose")))
saved = sorted(p.name for p in (tmp / "objections").glob("c0-*-reply.txt"))
check("the raw reply is archived next to the objection",
      saved == ["c0-check-reply.txt", "c0-claim-reply.txt"], ", ".join(saved) or "none")
check("and it is the reply, not the exception message",
      bool(saved) and "no verdict here, just prose"
      in (tmp / "objections" / "c0-check-reply.txt").read_text())
for p in (tmp / "objections").glob("c0-*-reply.txt"):
    p.unlink()
with_run(lambda *a, **k: Done(1, "", "Invalid API key"))
check("a lens that died before replying writes no reply file",
      not list((tmp / "objections").glob("c0-*-reply.txt")))

print("\n--- the digest recovers a dead lens's archived refutation ----------------")
# _closures fixed the capture path, but only for deaths captured after it landed. The deaths already
# in the archive keep their synthetic "not audited ... re-propose it unchanged" text, which is the
# opposite of what their replies say. ledger_digest re-parses the reply instead.
(tmp / "objections").mkdir(exist_ok=True)
DEATH = ("LENS DID NOT COMPLETE — the claim was not audited on this lens (verdict was not valid "
         "JSON (x)). This is not a defect in the claim: re-propose it unchanged.")


def digest_objection(reply, death=DEATH, lens="claim"):
    p = tmp / "objections" / f"c7-{lens}-reply.txt"
    p.write_text(reply) if reply is not None else p.unlink(missing_ok=True)
    led = {"open": [], "tried": [], "accepted": [],
           "disputed": [{"cycle": 7, "claim": "c", "objections": [f"[{lens}] {death}"]}]}
    return json.loads(loop.ledger_digest(led))["disputed"][0]["objections"][0]


o = digest_objection('{"refuted": true, "defect": "LEG2 divides by the wrong denominator.}')
check("a recoverable death is shown as the refutation it was",
      "RECOVERED" in o and "LEG2 divides by the wrong denominator." in o, o[:100])
check("and it does not keep telling the agent to re-propose unchanged",
      "re-propose it unchanged" not in o, o[:100])
o = digest_objection('{"refuted": false, "defect": "}')
check("a recovered NON-refutation leaves the death notice alone", o.endswith(DEATH), o[-60:])
o = digest_objection("I could not decide. Maybe {later}.")
check("an unrecoverable reply leaves the death notice alone", o.endswith(DEATH), o[-60:])
o = digest_objection(None)
check("a death with no reply on disk leaves the death notice alone", o.endswith(DEATH), o[-60:])
o = digest_objection('{"refuted": true, "defect": "d."}', death="a real, substantive objection.")
check("a live objection is never overwritten by a stray reply file",
      o == "[claim] a real, substantive objection.", o[:80])
(tmp / "objections" / "c7-claim-reply.txt").unlink()

print("\n--- refute() itself distinguishes the three outcomes ---------------------")
real = subprocess.run
try:
    subprocess.run = lambda *a, **k: Done(0, verdict(False))
    check("survived -> None",
          loop.refute({"claim": "c"}, "e", ("check", "f"), "analyst") is None)
    subprocess.run = lambda *a, **k: Done(0, verdict(True, "hard-coded value"))
    check("refuted -> string",
          loop.refute({"claim": "c"}, "e", ("check", "f"), "analyst") == "[check] hard-coded value")
    subprocess.run = lambda *a, **k: Done(2, "", "boom")
    try:
        loop.refute({"claim": "c"}, "e", ("check", "f"), "analyst")
        check("died -> LensFailed", False, "returned instead of raising")
    except loop.LensFailed as exc:
        check("died -> LensFailed", True, str(exc)[:60])
finally:
    subprocess.run = real

print("\n--- a killed lens keeps its session transcript ---------------------------")
# A timeout discards stdout, but the claude CLI has already written the session to
# ~/.claude/projects/-home-mikael/<uuid>.jsonl. It must be found by its prompt, not by recency, and
# archived as a bounded tail that the death notice points at (analyst c987 [claim]).
def killed(cmd, **k):
    prompt = cmd[2]
    other = loop.TRANSCRIPTS / "decoy.jsonl"     # newest file, wrong prompt: must not be picked
    recs = [{"type": "queue-operation", "operation": "enqueue", "content": prompt},
            {"type": "user", "message": {"role": "user", "content": prompt}}]
    for i in range(12):
        recs.append({"type": "assistant", "message": {"content": [
            {"type": "text", "text": f"thinking aloud {i}"},
            {"type": "tool_use", "name": "Bash", "input": {"command": f"grep n{i}"}}]}})
        recs.append({"type": "user", "message": {"content": [
            {"type": "tool_result", "content": f"RESULT-{i:02d}"}]}})
    recs.append({"type": "assistant", "message": {"content": [
        {"type": "text", "text": "the anchor count is 5 of 20 — this refutes the claim"}]}})
    (loop.TRANSCRIPTS / f"{k.get('timeout')}-{len(list(loop.TRANSCRIPTS.iterdir()))}.jsonl"
     ).write_text("\n".join(json.dumps(r) for r in recs) + "\n")
    other.write_text(json.dumps({"type": "queue-operation", "content": "some other prompt"}) + "\n")
    raise subprocess.TimeoutExpired(cmd="claude", timeout=420)
objs = with_run(killed)
tp = tmp / "objections" / "c0-check-timeout-transcript.txt"
body = tp.read_text() if tp.exists() else ""
check("the dead lens's transcript tail is archived", tp.exists())
check("it holds the work in flight when killed",
      "this refutes the claim" in body and "RESULT-11" in body and "grep n11" in body)
check("bounded: only the last 8 tool results",
      "RESULT-04" in body and "RESULT-03" not in body, f"{len(body)} chars")
check("both attempts are kept", body.count("#### attempt") == 2, str(body.count("#### attempt")))
check("the death notice points at it, and still blocks",
      len(objs) == 2 and str(tp) in objs[0] and objs[0].startswith("[check] LENS DID NOT COMPLETE"))
check("the decoy session was not picked", "some other prompt" not in body)
real = subprocess.run
subprocess.run = lambda *a, **k: (_ for _ in ()).throw(subprocess.TimeoutExpired(cmd="c", timeout=1))
try:
    for f in loop.TRANSCRIPTS.iterdir():
        f.unlink()
    objs = loop.adversarial({"claim": "c2", "why": "w", "verify": "v", "expect": "e"}, "ev",
                            "analyst", cyc=1)
finally:
    subprocess.run = real
check("no transcript -> plain death notice, nothing archived",
      len(objs) == 2 and "transcript" not in objs[0]
      and not (tmp / "objections" / "c1-check-timeout-transcript.txt").exists())

# A lens killed once and rescued by the retry: the rescue's verdict must not orphan the archive.
def _rescued(second):
    n = {"i": 0}
    def fake(prop, evidence, lens, agent, tree=None):
        n["i"] += 1
        if lens[0] == loop.LENSES[0][0] and n["i"] == 1:
            e = loop.LensFailed("timed out after 420s")
            e.transcript = "TAIL-OF-THE-KILLED-RUN"
            raise e
        return second if lens[0] == loop.LENSES[0][0] else None
    return fake
real_refute, real_tries = loop.refute, loop.LENS_TRIES
loop.LENS_TRIES = 2
try:
    first = loop.LENSES[0][0]
    tp = tmp / "objections" / f"c7-{first}-timeout-transcript.txt"
    # refute() returns "[lens] defect", up to OBJ_MAX long. The pointer goes right after the tag:
    # the digest's last rung clips an objection to 400 chars, and a pointer at the END was eaten.
    loop.refute = _rescued(f"[{first}] a real defect " + "x" * 1500)
    objs = loop.adversarial({"claim": "c3"}, "ev", "analyst", cyc=7)
    check("rescue + objection: the objection names the killed run's tail",
          len(objs) == 1 and str(tp) in objs[0] and "a real defect" in objs[0]
          and loop.ORPHANED_TAILS == [str(tp)], repr(objs)[:160])
    check("the lens tag stays first, the pointer survives a 400-char clip with the defect",
          objs[0].startswith(f"[{first}] [") and str(tp) in loop._clip(objs[0], 400)
          and "a real defect" in loop._clip(objs[0], 400), objs[0][:200])
    check("a rescued objection is not mistaken for a lens death",
          loop.death_defect(7, objs[0]) == "" and "LENS DID NOT COMPLETE" not in objs[0])
    loop.refute = _rescued("untagged defect")
    objs = loop.adversarial({"claim": "c3"}, "ev", "analyst", cyc=9)
    check("an untagged objection still gets the pointer, in front",
          len(objs) == 1 and objs[0].startswith("[a killed earlier attempt")
          and objs[0].endswith("untagged defect"), repr(objs))
    loop.refute = _rescued(None)
    objs = loop.adversarial({"claim": "c3"}, "ev", "analyst", cyc=7)
    check("rescue + no objection: still accepted, the tail is handed to the caller",
          objs == [] and loop.ORPHANED_TAILS == [str(tp)] and tp.exists(), repr(objs))
    loop.refute = lambda *a, **k: None
    objs = loop.adversarial({"claim": "c3"}, "ev", "analyst", cyc=8)
    check("no death: nothing carried over from the previous call",
          objs == [] and loop.ORPHANED_TAILS == [])
    # The silent rescue is ACCEPTED, so the row's killed_lens_tails is the pointer's only home, and
    # ledger_digest is the only path from the ledger into the next prompt. It must pass it through.
    led = {"open": [], "tried": [], "disputed": [],
           "accepted": [{"cycle": 7, "claim": "c3", "killed_lens_tails": [str(tp), str(tp) + "2"]},
                        {"cycle": 8, "claim": "c4"}]}
    acc = json.loads(loop.ledger_digest(led))["accepted"]
    check("the digest shows an accepted row's killed-lens tails, every one whole",
          acc[0].get("killed_lens_tails") == [str(tp), str(tp) + "2"]
          and "killed_lens_tails" not in acc[1], repr(acc)[:200])
    # A rescue can sit in a cycle that ends DISPUTED or unlanded (7 of the first 22 did): those rows
    # carry the pointer too, and the digest passes it through from `disputed` and `tried` alike.
    led = {"open": [], "accepted": [],
           "disputed": [{"cycle": 9, "claim": "c5", "objections": ["[x] no"],
                         "killed_lens_tails": [str(tp)]}, {"cycle": 10, "claim": "c6"}],
           "tried": [{"cycle": 11, "kind": "change", "item": "c7", "killed_lens_tails": [str(tp)]}]}
    dig = json.loads(loop.ledger_digest(led))
    check("the digest shows a disputed row's and an unlanded row's killed-lens tails",
          dig["disputed"][0].get("killed_lens_tails") == [str(tp)]
          and "killed_lens_tails" not in dig["disputed"][1]
          and dig["tried"][0].get("killed_lens_tails") == [str(tp)], repr(dig)[:300])
    # Every row literal and change_gate return that follows adversarial() must name the tails.
    import ast
    tree = ast.parse(Path(loop.__file__).read_text())
    gate = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "change_gate")
    rets = [ast.unparse(r) for r in ast.walk(gate) if isinstance(r, ast.Return)
            and any(k in ast.unparse(r) for k in ("'disputed'", "'unlanded'", "'accepted'"))]
    check("change_gate names the tails on its disputed, unlanded and accepted returns",
          len(rets) == 3 and all("killed_lens_tails" in r for r in rets), repr(rets)[:300])
    src = Path(loop.__file__).read_text()
    check("both claim rows and the change row carry killed_lens_tails",
          src.count('**({"killed_lens_tails": list(ORPHANED_TAILS)} if ORPHANED_TAILS else {})') == 2
          and 'if extra.get("killed_lens_tails"):\n                row["killed_lens_tails"]' in src)
finally:
    loop.refute, loop.LENS_TRIES = real_refute, real_tries

print(f"\n{passed}/{passed + failed} passed")
sys.exit(1 if failed else 0)
