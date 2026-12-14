#!/usr/bin/env python3
"""Hand the analyst's new findings to the agent whose subject they are, to judge and to keep.

Operator, 2026-12-14: "Findings about training, for example, may be of interest to coach. It would
make sense to queue them to coach to decide if at all relevant, and if so coach should have them in
context in case material to my next conversation with it. Obviously I don't want to be nagged about
irrelevant things, but I can work out the thresholds in my conversations with coach." And:
"Finance and such stuff might go to valet."

So, once a day: the analyst facts published since the last run are sorted by subject, coach gets
training and health, valet gets money. Each is asked ONE question per finding, keep or drop, and
writes what it keeps into its own notebook, which is already in its context every time the
operator talks to it. Nothing is sent to the operator from here, ever.

Everything else (the estate's own plumbing) is NOT routed here: those findings already reach the
burndown agent through its `findings` prompt block (loop.py recent_findings) and the issue board.

A kept finding is also a CREDIT for the analyst's cadence (services/loop/cadence.py): an agent with
its own job judged it worth having. That is why the keep/drop answer is recorded by this script
and not left to the notebook alone.

    findings_route.py            # route what is new
    findings_route.py --dry      # show what would go to whom; no agent runs, nothing is recorded

State: ~/.local/state/findings-route.json (how far into the analyst's journal each agent has read).
A first run starts at the END of the journal: the backlog is summarised for the operator in
private-data/estate/analyst-findings.md and is not replayed into two notebooks.
"""
import json, re, sys, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agents"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "loop"))
import errlog
import cadence

HOME = Path.home()
MEMORY = HOME / "projects/moprox-memory"
JOURNAL = MEMORY / "journals" / "analyst.jsonl"
STATE = HOME / ".local/state/findings-route.json"
BATCH = 12                    # per agent per run; the rest waits for tomorrow, oldest first
BODY = 2500                   # characters of each fact shown to the judging agent

# Subject by the fact's name and one-line description. Coarse on purpose: the receiving agent is
# the judge of relevance, this only decides whose desk a finding lands on. Checked in order.
ROUTES = [
    ("valet", re.compile(r"\b(amex|swedbank|halifax|hsbc|statements?|finance|wallet|tapandpay|"
                         r"octopus|netflix|amazon|refunds?|invoice|direct debit|billing)\b", re.I)),
    ("coach", re.compile(r"\b(polar|technogym|wattbike|treadmill|strap|strength|training|workout|"
                         r"ultrahuman|ring|fitbit|apple-health|cuff|rhr|hrv|vo2\w*|spo2|sleep|"
                         r"weight|health-hints|hints|illness|deload|coach|athlete|protein)\b", re.I)),
]

ASK = """FINDINGS REVIEW. This is not a message from the operator and you must not message him.

The estate's analyst agent published the findings below since you last looked. They are in your
subject area. For each one decide: is this material to your work for him, something that should
change what you tell him or how you read his data, or that he would want raised when it next comes
up? Most will not be. Findings about the estate's own plumbing (a guard, a log line, a fix that
landed) are a "drop" unless they change what one of your numbers means.

How strict to be is his to set: if your notebook records what he does and does not want to hear
about from these findings, apply that. He has said he does not want to be nagged.

For each finding you KEEP, add one dated line in your own words to your notebook, under a heading
"Analyst findings worth knowing" (create it if absent; keep it to the 15 most useful lines, and
drop a line when it is superseded). Name the fact's slug in the line so the detail can be found in
~/projects/moprox-memory/<slug>.md. Do not raise a kept finding with him unprompted; it is context
for when the subject comes up.

Finish with ONLY this JSON, one entry per finding:
{"items": [{"slug": "...", "keep": true, "why": "one short sentence"}]}

FINDINGS:
"""


def route(slug, desc):
    text = slug.replace("-", " ") + " " + slug + " " + desc
    for agent, rx in ROUTES:
        if rx.search(text):
            return agent
    return None


def new_rows(seen):
    """Journal rows past line `seen` that publish a fact -> ([(slug, desc, body)], total lines)."""
    lines = JOURNAL.read_text().splitlines()
    out, skips = [], errlog.Skips("findings_route: parsing analyst.jsonl")
    for ln in lines[seen:]:
        try:
            e = json.loads(ln)
        except Exception as exc:
            skips.add(exc); continue
        slug = e.get("slug")
        if not slug or e.get("action") not in (None, "add"):
            continue
        try:
            doc = (MEMORY / f"{slug}.md").read_text()
        except FileNotFoundError:
            continue                    # retired since it was journalled: nothing to judge
        m = re.search(r"^description:\s*\"?(.*?)\"?\s*$", doc, re.M)
        body = doc.split("---", 2)[2].strip() if doc.startswith("---") and doc.count("---") >= 2 else doc
        out.append((slug, m.group(1) if m else "", body[:BODY]))
    skips.report(total=len(lines[seen:]))
    return out, len(lines)


def parse(text):
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        raise ValueError("no JSON object in the agent's answer: %r" % (text or "")[:300])
    return json.loads(m.group(0)).get("items") or []


def main():
    dry = "--dry" in sys.argv[1:]
    try:
        state = json.loads(STATE.read_text())
    except FileNotFoundError:
        state = None
    total = len(JOURNAL.read_text().splitlines())
    if state is None:
        state = {"seen": total, "pending": {}}
        print(f"findings-route: first run, starting at journal line {total}; nothing routed")
        if not dry:
            STATE.parent.mkdir(parents=True, exist_ok=True)
            STATE.write_text(json.dumps(state))
        return 0

    rows, total = new_rows(state["seen"])
    pending = state.setdefault("pending", {})           # agent -> [slug], waiting for a later run
    facts = {slug: (desc, body) for slug, desc, body in rows}
    unrouted = 0
    for slug, desc, _ in rows:
        agent = route(slug, desc)
        if agent:
            pending.setdefault(agent, []).append(slug)
        else:
            unrouted += 1
    state["seen"] = total
    print(f"findings-route: {len(rows)} new findings, {unrouted} left to the burndown feed, "
          + ", ".join(f"{a} has {len(v)} to judge" for a, v in sorted(pending.items()) if v))
    if dry:
        for a, v in sorted(pending.items()):
            for s in v:
                print(f"  {a}: {s}")
        return 0

    from run import run_agent
    failed = False
    for agent, slugs in sorted(pending.items()):
        batch, shown = slugs[:BATCH], []
        for slug in batch:
            if slug not in facts:                       # carried over from an earlier run
                try:
                    doc = (MEMORY / f"{slug}.md").read_text()
                except FileNotFoundError:
                    continue
                facts[slug] = ("", doc[:BODY])
            shown.append({"slug": slug, "summary": facts[slug][0], "text": facts[slug][1]})
        if not shown:
            pending[agent] = slugs[BATCH:]
            continue
        try:
            items = parse(run_agent(agent, ASK + json.dumps(shown, ensure_ascii=False, indent=1),
                                    timeout=900))
        except Exception as exc:
            # Left pending: the same findings are offered again tomorrow.
            errlog.err(f"findings-route: {agent} did not judge its {len(shown)} findings; they "
                       f"stay queued", exc)
            failed = True
            continue
        asked = {s["slug"] for s in shown}
        kept = [str(i.get("slug")) for i in items if i.get("keep") is True and i.get("slug") in asked]
        for slug in kept:
            cadence.mark(slug, "up", agent)
        missing = asked - {i.get("slug") for i in items}
        if missing:
            errlog.warn(f"findings-route: {agent} gave no verdict on {len(missing)} of {len(asked)} "
                        f"findings ({', '.join(sorted(missing))[:300]}); counted as dropped")
        print(f"findings-route: {agent} kept {len(kept)} of {len(asked)}"
              + (": " + ", ".join(kept) if kept else ""))
        pending[agent] = slugs[BATCH:]
        STATE.write_text(json.dumps(state))             # per agent, so a later failure loses nothing
    STATE.write_text(json.dumps(state))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
