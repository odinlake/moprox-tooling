#!/usr/bin/env python3
"""statements_import: card statements the operator dropped in Drive -> private-data/statements.

The operator uploads statement PDFs to Drive root. docwatch files a renamed copy and logs it in
filed.jsonl. Until 2026-12-14 a dev session then copied each PDF into statements/<card>/ by hand,
under the exact name finance/build.py demands; nothing did it automatically and the archive ran
five months stale.

WHAT DECIDES THE CARD AND THE DATES: THE PDF'S OWN TEXT, NEVER A FILE NAME.
  Halifax serves every statement as "Credit Card Statement.pdf", so five uploads arrive with one
  name. docwatch keys on the Drive id, so it files them fine, but its proposed names come from a
  model and are a hint at most. This script uses filed.jsonl only to shortlist candidates; the
  card, the account and the period are read from the statement itself, and the Drive id is what
  marks a file as done. Two different statements with one name are two files; the same statement
  uploaded twice is one (same bytes -> skipped; same period, different bytes -> refused at err
  level, the existing file is never overwritten).

It never deletes or overwrites. A gap in either series is reported at warning level, because
build.py refuses overlaps and bad names but cannot see a month that is simply absent.

    statements_import.py            # import what is new
    statements_import.py --dry      # say what would happen, write nothing
    statements_import.py --file X.pdf [...]   # classify local PDFs (no Drive, no state)
"""
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "lib"))
import errlog  # noqa: E402

STMT = Path(os.environ.get("STATEMENTS_DIR", os.path.expanduser("~/projects/private-data/statements")))
FILED = Path(os.path.expanduser("~/.local/state/docwatch/filed.jsonl"))
STATE = Path(os.path.expanduser("~/.local/state/statements-import.json"))
GDRIVE = HERE.parent / "drive" / "gdrive.py"

# The Amex account build.py's series is made of. Card ...51004 is a different account with its own
# history (see moprox-memory amex-second-account-safekey-lane); mixing it in would double the spend.
AMEX_ACCOUNT = "11005"
MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september",
          "october", "november", "december"]
_M = "|".join(MONTHS)


def _date(d, mon, y):
    return datetime.date(int(y), MONTHS.index(mon.lower()) + 1, int(d))


def classify(text):
    """-> (card, filename) for a statement this estate ingests, or (None, reason)."""
    low = text.lower()
    if "american express" in low or "membership number" in low:
        acct = re.search(r"xxxx-xxxxxx-(\d{5})", text)
        if not acct:
            return None, "Amex statement without a readable membership number"
        if acct.group(1) != AMEX_ACCOUNT:
            return None, f"Amex account ...{acct.group(1)}, not the ...{AMEX_ACCOUNT} series"
        m = re.search(rf"Statement Period\s+From\s+(\d{{1,2}})\s+({_M})\s+(?:(\d{{4}})\s+)?to\s+"
                      rf"(\d{{1,2}})\s+({_M})\s+(\d{{4}})", text, re.I)
        if not m:
            return None, "Amex statement without a readable 'Statement Period From .. to ..'"
        d1, m1, y1, d2, m2, y2 = m.groups()
        end = _date(d2, m2, y2)
        # The start carries no year; a period that starts in December ends in January.
        start = _date(d1, m1, y1 or y2)
        if start > end:
            start = start.replace(year=start.year - 1)
        if not 20 <= (end - start).days <= 40:
            return None, f"Amex period {start}..{end} is not about a month long"
        return "amex", f"{start}_{end}.pdf"
    if "halifax" in low:
        m = re.search(rf"^\s*(\d{{1,2}})\s+({_M})\s+(\d{{4}})\s+Minimum payment due", text, re.I | re.M)
        if not m:
            return None, "Halifax document without a statement date beside 'Minimum payment due'"
        return "halifax", f"{_date(*m.groups())}.pdf"
    return None, "neither an Amex nor a Halifax card statement"


def pdf_text(path):
    r = subprocess.run(["pdftotext", "-layout", str(path), "-"], capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError(f"pdftotext exit {r.returncode}: {r.stderr.strip()[:200]}")
    return r.stdout


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def place(src, dry=False):
    """Classify one local PDF and put it in the drop. -> (status, detail).
    status: imported | present | conflict | not-ours"""
    card, name = classify(pdf_text(src))
    if not card:
        return "not-ours", name
    dest = STMT / card / name
    if dest.exists():
        if sha(dest) == sha(src):
            return "present", f"{card}/{name}"
        return "conflict", f"{card}/{name} already exists with different content; kept the existing file"
    if card == "amex":                      # build.py refuses an overlap; do not create one
        s, e = (datetime.date.fromisoformat(x) for x in name[:-4].split("_"))
        for other in sorted((STMT / card).glob("*.pdf")):
            m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})_(\d{4}-\d{2}-\d{2})\.pdf", other.name)
            if m and datetime.date.fromisoformat(m.group(1)) <= e and s <= datetime.date.fromisoformat(m.group(2)):
                return "conflict", f"{card}/{name} overlaps {card}/{other.name}; not imported"
    if not dry:
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name("." + dest.name + ".part")   # dotfile: build.py ignores it mid-copy
        shutil.copyfile(src, tmp)
        os.replace(tmp, dest)
    return "imported", f"{card}/{name}"


def gaps():
    """Missing statements inside each series, as text. Amex periods must abut; Halifax statements
    fall monthly (the date wanders by a few days)."""
    out = []
    per = sorted(tuple(datetime.date.fromisoformat(x) for x in f.stem.split("_"))
                 for f in (STMT / "amex").glob("*_*.pdf"))
    for (_, e), (s, _) in zip(per, per[1:]):
        if (s - e).days > 1:
            out.append(f"amex: nothing between {e} and {s}")
    hal = sorted(datetime.date.fromisoformat(f.stem) for f in (STMT / "halifax").glob("*.pdf"))
    for a, b in zip(hal, hal[1:]):
        if (b - a).days > 40:
            out.append(f"halifax: nothing between {a} and {b}")
    return out


def candidates():
    """docwatch's log, shortlisted loosely. Loose on purpose: a wrong shortlist costs one download,
    a tight one silently drops a statement whose proposed name the model worded differently."""
    rows, skips = [], errlog.Skips(f"reading {FILED}")
    if not FILED.exists():
        errlog.die(f"statements_import: {FILED} is missing; docwatch has never run on this box?")
    lines = FILED.read_text().splitlines()
    for ln in lines:
        try:
            r = json.loads(ln)
        except Exception as exc:
            skips.add(exc)
            continue
        blob = " ".join(str(r.get(k) or "") for k in ("old_name", "proposed", "summary", "tags")).lower()
        if not str(r.get("old_name") or "").lower().endswith(".pdf"):
            continue
        if "statement" in blob and re.search(r"amex|american express|halifax", blob):
            rows.append(r)
    skips.report(total=len(lines))
    return rows


def fetch(file_id, into):
    r = subprocess.run([sys.executable, str(GDRIVE), "get", file_id, str(into)],
                       capture_output=True, text=True, timeout=300)
    pdfs = sorted(Path(into).glob("*"))
    if r.returncode != 0 or not pdfs:
        raise RuntimeError(f"gdrive get {file_id} exit {r.returncode}: {(r.stderr or r.stdout).strip()[:300]}")
    return pdfs[0]


def main(argv):
    dry = "--dry" in argv
    if "--file" in argv:
        for p in argv[argv.index("--file") + 1:]:
            print(p, "->", *place(p, dry=True))
        return 0
    done = json.loads(STATE.read_text()) if STATE.exists() else {}
    counts, failed = {}, 0
    for r in candidates():
        fid = r.get("drive_id")
        if not fid or fid in done:      # "_gaps" is the one non-id key
            continue
        try:
            with tempfile.TemporaryDirectory() as td:
                try:
                    src = fetch(fid, td)                       # the original, if still in root
                except Exception:
                    if not r.get("copy_id"):
                        raise
                    src = fetch(r["copy_id"], td)              # he deleted it: docwatch's copy
                status, detail = place(src, dry=dry)
        except Exception as exc:
            failed += 1                                        # not marked done: retried next run
            errlog.err(f"statements_import: could not import {r.get('old_name')!r} ({fid})", exc)
            continue
        counts[status] = counts.get(status, 0) + 1
        print(f"{status}: {r.get('old_name')!r} ({fid}) -> {detail}")
        if status == "conflict":
            errlog.err(f"statements_import: {r.get('old_name')!r} ({fid}): {detail}")
        done[fid] = {"status": status, "detail": detail, "at": datetime.datetime.now().isoformat(timespec="seconds")}
    g = gaps()
    if g != done.get("_gaps", []):                 # say it when it changes, not every hour
        for line in g:
            errlog.warn(f"statements_import: gap in the statement series, {line}")
        if not dry:
            done["_gaps"] = g
    if not dry:
        STATE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(done, indent=1))
        os.replace(tmp, STATE)
    print("statements_import:", ", ".join(f"{n} {s}" for s, n in sorted(counts.items())) or "nothing new",
          f"({failed} failed)" if failed else "")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
