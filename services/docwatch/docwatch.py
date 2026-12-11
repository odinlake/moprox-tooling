#!/usr/bin/env python3
"""docwatch — notice a document dropped in Drive ROOT, index it, file a renamed copy, say what it is.

The operator's habit is to drop scans and downloads straight into Drive root and deal with them
later; the 2026-07 reorg then sorted 3k of them in one batch (~/docindex). This is the incremental
half of that job: the batch pass is what happens once, this is what happens from now on.

WHAT IT DOES, per new file parented in root:
  1. extracts text (reusing ~/docindex/pipeline.py — same extractors, same download cache)
  2. one `claude -p` call returns BOTH the index fields (summary/tags/date/category/entities) and
     the filing decision (proposed name + destination folder)
  3. copies the file, under its proposed name, into that folder
  4. upserts it into docindex.db so mo.lan/docs finds it
  5. Telegrams a digest of what was filed and what it turned out to be

THE ORIGINAL IS LEFT ALONE, BY DESIGN. The operator's workflow is: read the digest, check the filed
copy, delete the original from root himself. So the copy is the renamed artefact and root stays his
inbox until he clears it — which is also why the digest links to both. Deleting an original after
filing is safe: dedup is on the source drive_id in filed.jsonl, which outlives the file.

(Incidentally the service account could not rename it anyway — measured 2026-08-26, the full `drive`
scope returns `unauthorized_client` and `drive.file` covers only files the app created. Noted so
nobody re-tests it, NOT as a gap to close: nothing here wants that scope.)

Drive's changes feed is the trigger — a saved startPageToken, polled. Not a webhook: the estate has
no inbound path from Google, which is the same reason private-web polls GitHub.
"""
import json, os, re, subprocess, sys, time
from pathlib import Path

sys.path.insert(0, os.path.expanduser("~/docindex"))
import pipeline                                   # extract/download/con — one source of truth
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import errlog
import gsa                                        # the SA credential, one retry on a refused refresh

KEYF = "/home/mikael/.config/claude-dev/google-sa.json"
SUB = "mikael@odinlake.net"
# drive.file is what lets us CREATE the copy; readonly is what lets us read the source. Full `drive`
# is not authorised for this client — see the module docstring.
SCOPES = ["https://www.googleapis.com/auth/drive.readonly",
          "https://www.googleapis.com/auth/drive.file"]
STATE = Path(os.environ.get("DOCWATCH_STATE", Path.home() / ".local/state/docwatch"))
# ABSOLUTE path, not "claude". systemd gives a unit the default PATH
# (/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin) and the CLI lives in
# ~/.local/bin — so subprocess.run(["claude", ...]) raised FileNotFoundError on every attempt from
# the day this was installed, and decide() swallowed it. Same resolution the loop harness uses.
CLAUDE = os.environ.get("CLAUDE_BIN") or str(Path.home() / ".local/bin/claude")
LOG = STATE / "filed.jsonl"
# A skip consumed the file's CHANGE. Drive will not report it again, so without this the document is
# unfiled for ever and nothing says so — which is exactly what happened to the operator's 42-page
# scan on 2026-08-27: seen once, skipped once, then "nothing new in root" for ever after.
PENDING = STATE / "pending.jsonl"
RETRY_MAX = int(os.environ.get("DOCWATCH_RETRY_MAX", "5"))
# Drive error reasons that will NEVER come good, however many times they are retried. A Google My
# Maps file (application/vnd.google-apps.map) reports capabilities.canCopy=false and canDownload=
# =false and answers a copy with 403 cannotCopyFile: the format simply has no Drive API
# representation to copy or export. Retrying that is not resilience, it is five identical Telegram
# messages about a file that can never be filed, which is what "Untitled map" did on 2026-09-21.
PERMANENT_REASONS = {"cannotCopyFile", "cannotDownloadFile", "cannotExportFile", "fileNotExportable"}
# The other half of that split, for the re-offer path. A 5xx or a rate limit is Drive saying "ask
# again", not "this is gone" — docwatch's own run died on `500 internalError` from this very API on
# 2026-10-21. Treating one as permanent evicts the document from pending.jsonl, which the re-offer
# loop's own comment calls the only route back once the change has aged out of the feed.
TRANSIENT_STATUSES = {429, 500, 502, 503, 504}
TRANSIENT_REASONS = {"internalError", "backendError", "rateLimitExceeded", "userRateLimitExceeded"}
# The changes feed is the one call with no second route: nothing downstream runs if the walk raises,
# so the run dies before it files, re-offers or saves anything. It is also the ONLY docwatch request
# Drive has been recorded answering with a 500 — 2026-10-21T23:40:57Z pid 3187591,
# `drive/v3/changes?pageToken=82375`, `internalError`, at `.execute()` — and a ten-minute timer makes
# it ~144 times a day. Nothing is lost when it raises (the page token only moves on the last page, so
# the next tick re-reads from the same place), but the run files nothing and systemd records a failed
# unit. Three attempts; after that it dies exactly as loudly as it did before.
WALK_TRIES = 3
FOLDER_MIME = "application/vnd.google-apps.folder"
MAXTXT = 8000
# Credential material must never reach the index, the digest, or a model prompt. This is not
# hypothetical: the July batch pass indexed github-recovery-codes.txt, accounts.txt and two others
# with their FULL TEXT stored in docindex.db and in the FTS table — so the codes are searchable at
# mo.lan/docs and through the docsearch MCP that every agent can call. Same pipeline, same database.
#
# Matching is on the FILENAME only. Reading the content to decide whether content is secret is the
# mistake itself, and a name is what the operator controls when they drop the file.
SECRET_NAME = re.compile(r"recovery[-_ ]?code|backup[-_ ]?code|2fa|otp|seed[-_ ]?phrase|mnemonic|"
                         r"password|passwd|credential|secret|api[-_ ]?key|private[-_ ]?key|"
                         r"id_(rsa|ed25519)|\.pem$|\.p12$|\.pfx$|keystore|vault", re.I)
SECRET_FOLDER = os.environ.get("DOCWATCH_SECRET_FOLDER", "Secrets")
# A run that suddenly wants to file hundreds of files is a signal that something is wrong (a restore,
# a sync loop, a bad page token), not a busy day. Stop and say so rather than reorganising the drive.
SANE_MAX = int(os.environ.get("DOCWATCH_MAX_PER_RUN", "25"))

# Home recordings for the Yoto (operator, 2026-10-04). An audio file named "Pappa läser: <book>" or
# "Daddy reads <book>" (likewise "Akiko läser/reads") is ALSO appended to that reader's playlist,
# after it is filed as usual. Keyed on cardId, not title, so renaming a playlist in the app does not
# break the route; both cards were made in the Yoto app (Daddy Reads 2026-09-29, Akiko Läser 09-28).
YOTO_ROUTES = [
    (re.compile(r"^(?:pappa|papa|daddy|dad)\s+(?:läser|laser|reads)\b", re.I), "ckpmj"),
    (re.compile(r"^akiko\s+(?:läser|laser|reads)\b", re.I), "gKv8S"),
]
MYO = Path(__file__).resolve().parents[1] / "yoto" / "myo.py"     # this tree's copy, never ~/projects


def yoto_route(name):
    """(cardId, chapter title) for a reader's recording, else None.

    The title is whatever follows the reader prefix, minus separators: "Akiko läser: Julia Äter
    Allt.m4a" -> "Julia Äter Allt". iPhone filenames arrive NFD-decomposed ("a" + combining
    diaeresis), so the name is NFC-normalised first or "läser" never matches."""
    import unicodedata
    stem = unicodedata.normalize("NFC", os.path.splitext(name)[0]).strip()
    for rx, card in YOTO_ROUTES:
        m = rx.match(stem)
        if m:
            return card, (stem[m.end():].strip(" :-–—_") or stem)
    return None


CURATE = """NEW RECORDING (curate mode, full permissions; see 'New home recordings' in your CLAUDE.md).
docwatch has just appended a home recording to a Yoto playlist. Finish it.
  card: {card} ({cardId}), chapter {chapter} of {chapters}, current chapter title: {title!r}
  original filename: {name!r}
  local audio file: {file}
  transcript excerpt (machine, may be garbled): {transcript}
The current title is just the filename, typed by the operator on a phone: treat it as a hint for
finding the book, nothing more. It can be wrong in any way (typos, missing accents, Title Case,
initials like "AO ...", a partial title). Once the book is identified, set the chapter title to
its OFFICIAL published title exactly (spelling, accents, letter case) with `yoto retitle` (it moves
the cover file with the title). A story from a collection ("Bamse 1" = part 1 of a Bamse collection)
is titled "<collection hero>: <official story title>", e.g. "Bamse: Skalmans märkliga bil". Keep the filename title only if you could
not identify the book for certain, and say so."""


def curate(row):
    """Hand a freshly added recording to bard in curate mode, and post bard's one-line report.
    Best effort: the recording is already on the card, so a failure here costs only the cover."""
    c = row.pop("_curate", None)
    if not c:
        return
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agents"))
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "forward"))
    import run, tg
    try:
        msg = run.run_agent("bard-curate", CURATE.format(**c), timeout=1200)
    except BaseException as e:
        errlog.err(f"docwatch: bard could not curate {c['title']!r} on {c['card']}: {type(e).__name__}: {e}")
        msg = f"⚠️ could not finish {c['title']!r} ({type(e).__name__}); the playlist image may lack it."
    # The playlist's own image is a collage of its books, so it is a book behind until rebuilt from
    # the covers bard just saved. Deterministic, so it does not depend on bard remembering to.
    rc = Path(__file__).resolve().parents[1] / "yoto" / "reader_cover.py"
    try:
        r = subprocess.run([sys.executable, str(rc), c["cardId"]], capture_output=True, text=True, timeout=300)
        if r.returncode == 0:
            o = json.loads(r.stdout.strip().splitlines()[-1])
            msg += f"\nPlaylist image updated: {len(o['books'])} books" + (
                f" (no cover yet: {', '.join(o['no_cover'])})" if o["no_cover"] else "") + "."
        else:
            raise RuntimeError(((r.stderr or r.stdout).strip().splitlines() or ["no output"])[-1])
    except Exception as e:
        errlog.err(f"docwatch: rebuilding the {c['card']} playlist image failed", e)
        msg += f"\n⚠️ playlist image not updated: {e}"
    try:
        tg.send(msg, agent="bard")
    except BaseException as e:
        errlog.err(f"docwatch: posting bard's report failed: {type(e).__name__}: {e}")


def to_yoto(rec, row):
    """Append a filed recording to its reader's Yoto playlist; note the outcome on the digest row.
    A failure is loud but does not undo the filing: `yoto append <card> <file>` redoes it by hand,
    and is idempotent on the audio."""
    hit = yoto_route(rec["name"])
    if not hit or rec["bucket"] != "audio":
        return
    card, title = hit
    path = pipeline.dl_path(rec["key"], rec["name"])
    try:
        r = subprocess.run([sys.executable, str(MYO), "append", card, path, "--title", title],
                           capture_output=True, text=True, timeout=900)
        out = json.loads(r.stdout.strip().splitlines()[-1]) if r.returncode == 0 and r.stdout.strip() else None
    except Exception as e:
        out, r = None, None
        errlog.err(f"docwatch: yoto append of {rec['name']!r} raised", e)
    if out:
        if out["status"] == "added":
            row["_curate"] = {**out, "file": path, "name": rec["name"],
                              "transcript": (rec.get("text") or "")[:1500]}
        verb = "added to" if out["status"] == "added" else "already on"
        row["yoto"] = f"🎧 {verb} Yoto **{out['card']}** as chapter {out['chapter']}: {out['title']}"
    else:
        tail = ((r.stderr or r.stdout or "").strip().splitlines() or ["no output"])[-1] if r else "see journal"
        why = tail[:200]
        errlog.err(f"docwatch: yoto append of {rec['name']!r} to {card} failed: {why}")
        row["yoto"] = f"⚠️ not added to Yoto ({why}). Retry: `yoto append {card} {path}`"

_svc = None


def drive():
    global _svc
    if _svc is None:
        c = gsa.credentials(KEYF, SCOPES, SUB)
        _svc = build("drive", "v3", credentials=c, cache_discovery=False)
    return _svc


def state_load():
    STATE.mkdir(parents=True, exist_ok=True)
    p = STATE / "state.json"
    return json.loads(p.read_text()) if p.exists() else {}


def state_save(s):
    (STATE / "state.json").write_text(json.dumps(s, indent=1))


def bucket_of(mime, name):
    """Which extractor pipeline.extract() should use. Mirrors the buckets the batch pass assigned."""
    if mime == "application/pdf":
        return "pdf"
    if mime.startswith("image/"):
        return "image"
    if mime.startswith("audio/"):
        return "audio"
    if mime.startswith("application/vnd.google-apps"):
        return "gdoc"
    if mime.startswith("text/") or mime in ("application/json", "application/xml"):
        return "text"
    if re.search(r"\.(docx?|xlsx?|xlsm|pptx?|odt|ods|odp)$", name or "", re.I):
        return "office"
    return "other"


def taxonomy(root_id):
    """Existing folders, two levels under root -> {"People/Mikael": id}. Read fresh each run: the
    operator adds folders by hand and a stale cache would silently file into the wrong tree."""
    out = {}
    tops = drive().files().list(
        q=f"'{root_id}' in parents and mimeType='{FOLDER_MIME}' and trashed=false",
        fields="files(id,name)", pageSize=100).execute().get("files", [])
    for t in tops:
        out[t["name"]] = t["id"]
        subs = drive().files().list(
            q=f"'{t['id']}' in parents and mimeType='{FOLDER_MIME}' and trashed=false",
            fields="files(id,name)", pageSize=200).execute().get("files", [])
        for s in subs:
            out[f"{t['name']}/{s['name']}"] = s["id"]
    return out


# The naming convention is NOT re-derived here — it is the one from ~/docindex/rename2.py, which was
# tuned against operator corrections over 3k files. Changing it here would silently fork the archive
# into two conventions, so it is quoted rather than paraphrased.
RULES = """You normalise personal-archive filenames to the convention:
  <date>_<subject>_<doctype-and-descriptors>.<ext>
- date: the DOCUMENT'S OWN date (issue date for ID docs, written date for letters, statement period,
  etc). Prefer the content's stated date over the filename. Granularity: YYYY-MM is enough for ID
  documents/certificates; use YYYY-MM-DD when the exact day is integral (dated letters, receipts);
  YYYY if that's all that is known. OMIT the field entirely if no date is known — NEVER invent one.
- subject: the person (mikael/rie/akiko/yuko), institution (hsbc/cassini/hmrc/skatteverket...), or
  property the record belongs to; lowercase.
- doctype+descriptors: what the document IS, then qualifiers. PRESERVE every meaning-bearing token
  from the original name (photo, cover-letter, translation, scale, front/back, page1, lowres, draft,
  application, form, receipt...). Dropping such a token CHANGES THE MEANING and is the worst error:
  a "passport photo" is not a "passport". You may rephrase/normalise wording and drop true
  redundancies, but never drop distinguishing content. All lowercase; hyphens inside fields;
  underscores between the three fields; keep the original extension; ASCII only."""


def decide(name, mime, context, is_file, folders):
    """One claude -p call: index fields AND filing decision. One call rather than three because they
    read the same document and disagreeing about what it is would be worse than either answer."""
    listing = "\n".join("  " + f for f in sorted(folders))
    body = (f"[document text follows]\n{context}" if not is_file
            else f"[the document is at {context} — Read it, it is a scan or image]")
    prompt = f"""{RULES}

You are also cataloguing this document for a personal archive index.

Original filename: {name}
MIME: {mime}

Choose a destination folder from EXACTLY this list — never invent one:
{listing}
If nothing fits, or you are not confident what the document is, use "00 Inbox/_needs-review".
Prefer the most specific folder that clearly fits. A document about one person goes under
People/<Name>; something concerning the family or the children jointly goes under Family/...;
anything tied to an address goes under Properties/<address>.

{body}

Reply with ONLY minified JSON, no prose or fences:
{{"summary":"<=240 chars, factual, include key names/dates/numbers/amounts",
 "tags":["5-12 lowercase tags"],
 "entities":["people/orgs named"],
 "doc_date":"YYYY-MM-DD or YYYY-MM or YYYY or empty",
 "category":"{pipeline.CATS}",
 "proposed":"<the convention filename>",
 "folder":"<one path from the list above>",
 "confidence":"high|medium|low"}}"""
    last = "no attempt made"
    for attempt in range(3):
        try:
            r = subprocess.run([CLAUDE, "-p", "--dangerously-skip-permissions", prompt],
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300)
            out = r.stdout or ""
            i, j = out.find("{"), out.rfind("}")
            if i >= 0 and j > i:
                return json.loads(out[i:j + 1])
            last = (f"exit {r.returncode}, no JSON in {len(out)} chars of stdout; "
                    f"stderr: {(r.stderr or '')[:200]}")
        except subprocess.TimeoutExpired:
            last = "timed out after 300 s"
        except Exception as exc:                    # FileNotFoundError, bad JSON, anything
            last = f"{type(exc).__name__}: {exc}"
        errlog.warn(f"docwatch: decide() attempt {attempt + 1}/3 failed for {name!r} — {last}")
        time.sleep(5 * (attempt + 1))
    # Three failures is not a quiet outcome: it means nothing can be filed, for any document. The
    # original code returned None here silently and the only trace was "skipped 1" in the journal
    # with the reason visible nowhere but a Telegram line.
    errlog.err(f"docwatch: decide() gave up on {name!r} after 3 attempts — last: {last}")
    return None


def upsert(f, d, copy_id, dest):
    """Put it in docindex.db so mo.lan/docs can find it. Same columns the batch pass writes; the
    embedding and FTS row are left to the next pipeline run rather than duplicated here."""
    c = pipeline.con()
    c.execute("""INSERT OR REPLACE INTO files
                 (key,drive_id,path,name,mime,bucket,summary,tags,entities,doc_date,category,
                  extracted_text,sampled,status,proposed,error,updated)
                 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'enriched',?,'',?)""",
              (f["key"], f["drive_id"], dest, d["proposed"], f["mime"], f["bucket"],
               d.get("summary", ""), json.dumps(d.get("tags", [])), json.dumps(d.get("entities", [])),
               d.get("doc_date", ""), d.get("category", "other"), (f.get("text") or "")[:MAXTXT], 0,
               f"{dest}/{d['proposed']}", time.strftime("%Y-%m-%dT%H:%M:%S")))
    c.commit()
    c.close()


def notify(filed, skipped, given_up=()):
    if not filed and not skipped and not given_up:
        return
    lines = [f"**{len(filed)} document(s) filed from Drive root**"]
    for r in filed:
        flag = "" if r["confidence"] == "high" else f" _({r['confidence']} confidence)_"
        # Both links on purpose: the operator's workflow is to check the filed copy and then delete
        # the original himself, so the message has to make both reachable in one tap each.
        lines.append(
            f"\n**{r['proposed']}**{flag}\n{r['folder']}\n{r['summary']}"
            f"\n[filed copy](https://drive.google.com/file/d/{r['copy_id']}/view)"
            f" · [original: {r['old_name']}](https://drive.google.com/file/d/{r['drive_id']}/view)"
            + (f"\n{r['yoto']}" if r.get("yoto") else ""))
    for r in skipped:
        # A permanent refusal is a different message from a transient one. It is not "this failed,
        # I will try again", it is "nothing will ever file this, here it is, deal with it or leave
        # it" — and saying so once is the difference between a useful note and five identical ones.
        if r.get("permanent"):
            lines.append(f"\n⚠️ **{r['old_name']}** — cannot be filed, and I will not raise it "
                         f"again: {r['why']}"
                         f"\n[open it](https://drive.google.com/open?id={r['drive_id']})")
        else:
            lines.append(f"\n⚠️ **{r['old_name']}** — not filed: {r['why']}")
    for r in given_up:
        # Reaching RETRY_MAX used to drop a file from the retry set in silence, which is the exact
        # shape of the 2026-08-27 lost scan this file already warns about, just five runs later.
        lines.append(f"\n⚠️ **{r['name']}** — giving up after {r['tries']} attempts. Last reason: "
                     f"{r.get('last_why', 'unknown')}"
                     f"\n[open it](https://drive.google.com/open?id={r['id']})")
    lines.append("\n_Originals left in root for you to delete once you've checked the copy._")
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "forward"))
        import tg
        tg.send("\n".join(lines), agent="docwatch")
    except BaseException as e:                      # tg.creds() raises SystemExit without telegram.env
        errlog.err(f"docwatch: notify failed: {type(e).__name__}: {e}")


def log_given_up(given_up):
    """The journal half of the abandonment notice. Two announcement sites need it, so it is one
    function: a second copy of this sentence is a second chance to say it differently."""
    for g in given_up:
        errlog.warn(f"docwatch: giving up on {g['name']!r} after {g['tries']} attempts — "
                    f"{g.get('last_why', 'unknown')}")


def transient_http(e):
    """True if Drive is saying "ask again" rather than "this is gone". The copy sites already make
    this split the other way round with PERMANENT_REASONS; the re-offer path made it nowhere."""
    return (getattr(getattr(e, "resp", None), "status", 0) in TRANSIENT_STATUSES
            or http_reason(e) in TRANSIENT_REASONS)


def http_reason(e):
    """The machine-readable `reason` out of an HttpError, or "" if it has none."""
    try:
        return (json.loads(e.content.decode())["error"]["errors"][0].get("reason") or "")
    except Exception:
        return ""


def changes_page(token):
    """One page of the changes feed, asked again while Drive is saying "ask again".

    This call had no handler at all — not even the PERMANENT_REASONS split the copy sites make and
    the re-offer path borrowed. Exhaustion re-raises on purpose: the module-level handler's err line
    is the only thing that named the cause of the 2026-10-21 death, and a feed still answering 500
    after WALK_TRIES attempts is not something to be quieter about than before."""
    for attempt in range(1, WALK_TRIES + 1):
        try:
            return drive().changes().list(
                pageToken=token, pageSize=200, restrictToMyDrive=True,
                fields="nextPageToken,newStartPageToken,changes(fileId,removed,file(id,name,mimeType,parents,trashed,capabilities(canCopy)))"
            ).execute()
        except HttpError as exc:
            if attempt == WALK_TRIES or not transient_http(exc):
                raise
            errlog.warn(f"docwatch: changes feed answered "
                        f"{getattr(exc.resp, 'status', '?')} "
                        f"{http_reason(exc) or 'no reason given'} at page token {token} — asking "
                        f"again, attempt {attempt + 1}/{WALK_TRIES}")
            time.sleep(attempt)


def pending_load():
    """Files seen before and not yet filed, with an attempt count. Bounded: a document that fails
    RETRY_MAX times is dropped from the retry set rather than retried until the heat death."""
    out = {}
    if PENDING.exists():
        for line in PENDING.read_text().splitlines():
            try:
                r = json.loads(line)
                out[r["id"]] = r
            except Exception as exc:
                errlog.skip("docwatch: parsing pending.jsonl", exc)
    return out


def pending_save(p):
    PENDING.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in p.values()))


def main():
    st = state_load()
    only = None
    for a in sys.argv[1:]:
        if a.startswith("--file="):
            only = a.split("=", 1)[1]
    root_id = drive().files().get(fileId="root", fields="id").execute()["id"]

    if not st.get("page_token"):
        # First run establishes the baseline and files nothing: everything already in root predates
        # the watcher and is the batch pass's business, not ours.
        st["page_token"] = drive().changes().getStartPageToken().execute()["startPageToken"]
        st["root_id"] = root_id
        state_save(st)
        print(f"docwatch: baseline set at page token {st['page_token']}; nothing filed on first run")
        return 0

    seen = set()
    if LOG.exists():
        for line in LOG.read_text().splitlines():
            try:
                seen.add(json.loads(line)["drive_id"])
            except Exception:
                pass

    new, token = [], st["page_token"]
    feed_from = token                               # where this run's feed read started
    while token:
        resp = changes_page(token)
        for ch in resp.get("changes", []):
            f = ch.get("file") or {}
            if ch.get("removed") or f.get("trashed") or f.get("mimeType") == FOLDER_MIME:
                continue
            if root_id not in (f.get("parents") or []):
                continue                            # only root — the operator's drop spot
            if f["id"] in seen:
                continue
            new.append(f)
        token = resp.get("nextPageToken")
        if not token:
            st["page_token"] = resp.get("newStartPageToken", st["page_token"])

    # Re-offer anything seen before and never filed. Their change is long gone from the feed, so
    # this list is the only route back for them.
    pend = pending_load()
    given_up = []
    for fid, rec in list(pend.items()):
        if fid in seen:
            continue
        if rec.get("tries", 0) >= RETRY_MAX:
            # Announce the abandonment ONCE, then stay quiet about it for good.
            if not rec.get("told"):
                rec["told"] = True
                given_up.append(rec)
            continue
        try:
            new.append(drive().files().get(
                fileId=fid,
                fields="id,name,mimeType,parents,trashed,capabilities(canCopy)").execute())
        except HttpError as exc:
            # Dropping the record is final: the change that announced this file is long gone from
            # the feed, so pending IS the route back and nothing else will ever offer it again.
            # That is the right answer to "notFound"/"forbidden" and the wrong one to a 500. This
            # endpoint has never been recorded returning one: the run that died on 2026-10-21 died
            # on a 500 from the CHANGES feed, a different call, now handled in changes_page(). So
            # this arm is for the error class, not for an episode measured here. A transient
            # failure spends an attempt instead, which RETRY_MAX already bounds and the give-up
            # path already announces, so it cannot retry until the heat death either.
            if transient_http(exc):
                rec["tries"] = rec.get("tries", 0) + 1
                rec["last_why"] = (f"Drive could not be asked for it "
                                   f"({getattr(exc.resp, 'status', '?')} "
                                   f"{http_reason(exc) or 'no reason given'})")
                errlog.warn(f"docwatch: pending {fid} could not be re-read ({exc}) — keeping it, "
                            f"attempt {rec['tries']}/{RETRY_MAX}")
            else:
                errlog.warn(f"docwatch: pending {fid} is no longer readable ({exc}) — dropping it")
                pend.pop(fid, None)

    if only:                                        # --file=<id>: one document, on demand
        # Replacing `new` throws away everything the feed just handed us, and the walk above has
        # already moved st["page_token"] past it — so a hand-aimed run CONSUMED the changes it
        # never looked at, the same way the sane-run cap did before 97cee967. Measured 2026-10-22
        # on a stubbed Drive: 3 feed-discovered documents were in neither filed.jsonl nor
        # pending.jsonl afterwards, and the next run said "nothing new in root".
        #
        # A --file run is an instruction about ONE document, not a feed read. Put the token back
        # where it was and the normal run re-offers them; `seen` keeps the one we file here from
        # coming round twice.
        st["page_token"] = feed_from
        new = [drive().files().get(
            fileId=only,
            fields="id,name,mimeType,parents,trashed,capabilities(canCopy)").execute()]

    new = {f["id"]: f for f in new}.values()        # a file edited twice is still one file
    if not new:
        # EVERYTHING the re-offer loop above just decided is in `pend` and nowhere else, and this
        # return used to leave without writing it — on 130 of the 132 runs of 2026-10-21, because
        # "nothing new in root" is what a ten-minute timer over an empty folder prints. So on the
        # only path a pending document is normally handled on:
        #   * a spent attempt was not spent. The re-read of a document Drive answers with 500
        #     logged "attempt 1/5" and then dropped the increment, so RETRY_MAX bounded nothing and
        #     the same warn repeated every run for ever — the heat death the comment above says it
        #     cannot reach.
        #   * "dropping it" dropped nothing. The record removed for a permanent refusal was back on
        #     disk, re-read and re-refused on the next run, with the journal still saying it had
        #     gone.
        #   * the give-up was announced on no channel. `told` was set in memory and thrown away
        #     with it, so the notice waited for an unrelated document to arrive in root — the one
        #     event it has nothing to do with. 28 runs filed or skipped anything in the 45 days to
        #     2026-10-22, the gaps between them reach 7 days, and all 28 said "gave up on 0".
        # None of it is the retry set's business to re-derive, so save it and say it here too.
        pending_save(pend)
        state_save(st)
        notify([], [], given_up)
        log_given_up(given_up)
        print("docwatch: nothing new in root"
              + (f"; gave up on {len(given_up)}" if given_up else ""))
        return 0
    if len(new) > SANE_MAX:
        # This bail-out used to save the ADVANCED page token and record the files nowhere, so the
        # changes it declined were consumed: measured 2026-10-22 on a stubbed Drive, 3 over-cap
        # documents were already unrecoverable one run later and the next run said "nothing new in
        # root". The advice in the message below could not work — by the time the cap is raised the
        # feed has nothing left to re-offer. Park them in the retry set instead, which is the route
        # back this file already built for the per-file skip path.
        #
        # No try is spent on them: the cap is not the document's fault, and re-offering is bounded
        # by this err firing on every run until the operator raises the cap or clears root.
        for f in new:
            e = pend.setdefault(f["id"], {"id": f["id"], "name": f["name"], "tries": 0})
            e["last_why"] = f"over the {SANE_MAX}-file sane-run cap"
        for r in given_up:      # notify() does not run on this path — do not mark it announced
            r.pop("told", None)
        pending_save(pend)
        state_save(st)
        errlog.err(f"docwatch: {len(new)} new files in root exceeds the {SANE_MAX} sane-run cap — "
                   f"filing NOTHING, and parking all {len(new)} in the retry set so they are "
                   f"re-offered. This looks like a restore or a sync loop, not a normal drop. "
                   f"Raise DOCWATCH_MAX_PER_RUN deliberately if it really is a bulk import.")
        return 0

    folders = taxonomy(root_id)
    filed, skipped = [], []
    for f in new:
        fid, name, mime = f["id"], f["name"], f["mimeType"]

        if SECRET_NAME.search(name):
            # Filed, never read. No extract, no model call, no text in the index, nothing quoted in
            # the digest — the whole point is that this document's CONTENT never leaves Drive.
            if SECRET_FOLDER not in folders:
                skipped.append({"drive_id": fid, "old_name": name,
                                "why": f"looks like credential material and there is no "
                                       f"{SECRET_FOLDER!r} folder to file it in — create one"})
                continue
            try:
                cp = drive().files().copy(fileId=fid, body={"name": name,
                                          "parents": [folders[SECRET_FOLDER]]},
                                          fields="id").execute()
            except HttpError as e:
                skipped.append({"drive_id": fid, "old_name": name,
                                "permanent": http_reason(e) in PERMANENT_REASONS,
                                "why": f"Drive refused the copy ({getattr(e.resp,'status','?')} "
                                       f"{http_reason(e) or 'no reason given'})"})
                continue
            rec = {"key": f"docwatch:{fid}", "drive_id": fid, "name": name, "mime": mime,
                   "bucket": bucket_of(mime, name), "text": ""}
            upsert(rec, {"proposed": name, "summary": "Credential material — deliberately not read "
                         "or indexed. Filename only.", "tags": ["secret", "not-indexed"],
                         "entities": [], "doc_date": "", "category": "reference",
                         "confidence": "high"}, cp["id"], SECRET_FOLDER)
            row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "drive_id": fid, "copy_id": cp["id"],
                   "old_name": name, "proposed": name, "folder": SECRET_FOLDER,
                   "summary": "credential material — filed unread", "confidence": "high"}
            with open(LOG, "a") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            filed.append(row)
            errlog.warn(f"docwatch: {name!r} filed to {SECRET_FOLDER} UNREAD (name matched the "
                        f"credential pattern). Drive is not a secret store — consider Vaultwarden.")
            continue

        # Ask before trying. Drive publishes canCopy on the file itself, so a format it will never
        # hand over (My Maps, Sites, some shared-drive items) can be recognised without burning a
        # request, a model call and a Telegram message to be told 403 for the fifth time.
        if f.get("capabilities") and not f["capabilities"].get("canCopy", True):
            skipped.append({"drive_id": fid, "old_name": name, "permanent": True,
                            "why": f"Drive says this file cannot be copied at all "
                                   f"(type {mime.rsplit('.', 1)[-1]}); it has no API form to file"})
            continue

        rec = {"key": f"docwatch:{fid}", "drive_id": fid, "name": name, "mime": mime,
               "bucket": bucket_of(mime, name)}
        try:
            context, is_file, _ = pipeline.extract(rec)
        except Exception as e:
            skipped.append({"drive_id": fid, "old_name": name,
                            "why": f"could not extract text ({type(e).__name__})"})
            continue
        rec["text"] = "" if is_file else context
        d = decide(name, mime, context, is_file, folders)
        if not d or not d.get("proposed") or d.get("folder") not in folders:
            skipped.append({"drive_id": fid, "old_name": name,
                            "why": "no usable filing decision returned"})
            continue
        dest = d["folder"]
        try:
            cp = drive().files().copy(fileId=fid,
                                      body={"name": d["proposed"], "parents": [folders[dest]]},
                                      fields="id").execute()
        except HttpError as e:
            skipped.append({"drive_id": fid, "old_name": name,
                            "permanent": http_reason(e) in PERMANENT_REASONS,
                            "why": f"Drive refused the copy ({getattr(e.resp,'status','?')} "
                                   f"{http_reason(e) or 'no reason given'})"})
            continue
        upsert(rec, d, cp["id"], dest)
        row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "drive_id": fid, "copy_id": cp["id"],
               "old_name": name, "proposed": d["proposed"], "folder": dest,
               "summary": d.get("summary", ""), "confidence": d.get("confidence", "medium")}
        to_yoto(rec, row)
        with open(LOG, "a") as fh:                  # "_" keys are in-run hand-offs, not the record
            fh.write(json.dumps({k: v for k, v in row.items() if not k.startswith("_")},
                                ensure_ascii=False) + "\n")
        filed.append(row)

    for r in filed:                                 # filed at last — stop offering it
        pend.pop(r["drive_id"], None)
    for s in skipped:
        fid = s.get("drive_id")
        if not fid:
            continue
        e = pend.setdefault(fid, {"id": fid, "name": s["old_name"], "tries": 0})
        e["tries"] += 1
        e["last_why"] = s["why"]
        # Retrying something Drive has refused on principle is not resilience. Park it, say so
        # once, and never raise it again unless the operator asks with --file.
        if s.get("permanent"):
            e["permanent"] = True
            e["tries"] = max(e["tries"], RETRY_MAX)
            # The permanent note above has just said "I will not raise it again". Mark it told, or
            # the give-up path announces the very same file a second time on the next run and makes
            # a liar of it.
            e["told"] = True
    pending_save(pend)

    state_save(st)
    curating = [r for r in filed if r.get("_curate")]
    for r in curating:
        r["yoto"] += " (bard is fetching its cover)"
    notify(filed, skipped, given_up)
    for r in curating:
        curate(r)
    for s in skipped:                               # the digest is not a log; the journal is
        errlog.warn(f"docwatch: skipped {s['old_name']!r} — {s['why']}")
    log_given_up(given_up)
    print(f"docwatch: filed {len(filed)}, skipped {len(skipped)}, gave up on {len(given_up)}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        # Every SURVIVABLE failure in this file goes through errlog; the fatal one did not. An
        # uncaught exception reaches journald through Python's default excepthook, which writes to
        # stderr with no `<N>` prefix, and journald files an un-prefixed stderr line at PRIORITY=6
        # — so the only err-level record a dead docwatch left was systemd's own generic "Failed to
        # start docwatch.service", which names no cause at all.
        #
        # Measured on claude-dev at 2026-10-15T13:27:27Z: the run died on the FIRST Drive call in
        # main() and left 55 journal rows, every one of them PRIORITY=6, including the only line
        # that identifies the fault — `google.auth.exceptions.RefreshError: ('unauthorized_client:
        # Client is unauthorized to retrieve access tokens using this method, or client not
        # authorized for any of the scopes requested.', ...)`. A credential failure is a different
        # repair from a Drive outage or a bad page token, and a `priority=3` query could not tell
        # them apart because it returned none of them.
        #
        # Same idiom as godnattkvart.py: name the cause at err, then `raise`. The traceback and the
        # non-zero exit are untouched, so the unit-failed incident still fires — this only stops the
        # sentence that explains it from being filed below the level anything queries.
        errlog.err("docwatch: died before it finished filing", e)
        raise
