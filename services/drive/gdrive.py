#!/usr/bin/env python3
"""gdrive: the estate's command-line access to the operator's Google Drive, for every agent.

Why this exists. The Drive connectors agents get by default cap an upload at 10 MB, take one file
per call, and only accept files that arrived as chat attachments. On 2026-12-06 an ad-hoc chat
spent minutes putting 15 photos in Drive that way and then failed on a 19 MB video. This tool has
no size limit (chunked, resumable, retried), takes many files or a whole directory in one call, and
works on any local path.

    gdrive put FILE_OR_DIR... --to DEST [--name NAME]   upload (directories recursively)
    gdrive get SRC [LOCAL_DIR]                           download a file, or a folder recursively
    gdrive ls [DEST]                                     list a folder (default: My Drive root)
    gdrive find TEXT                                     search names and contents
    gdrive mkdir DEST                                    create a folder path, print its link

DEST / SRC is any of:
    a Drive URL or a bare file/folder id
    /Some/Path          from the top of My Drive (put and mkdir create missing folders)
    some/path           relative: under /agent, the agents' own subtree (same as drive-put)

`put` skips a file whose name and content are already in the destination, so a re-run after a
failure only sends what is missing. Every command prints plain lines; `--json` gives one JSON
object per line instead.

Limits, from the auth (service account, domain-wide delegation, scopes drive.readonly +
drive.file): it can READ everything and CREATE anywhere, but it can only rename, move, overwrite or
trash files that this tool itself created. There is deliberately no delete verb.
"""
import argparse, hashlib, io, json, mimetypes, os, re, sys, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import errlog  # noqa: E402

KEY = os.path.expanduser("~/.config/claude-dev/google-sa.json")
SUBJECT = "mikael@odinlake.net"
SCOPES = ["https://www.googleapis.com/auth/drive.readonly",
          "https://www.googleapis.com/auth/drive.file"]
AGENT_ROOT = "14dCaUKDP-4zkbTixtCC09Jpa6-gOhr-5"    # Drive /agent
FOLDER = "application/vnd.google-apps.folder"
CHUNK = 8 * 1024 * 1024                              # resumable chunk; must be a multiple of 256 KiB
RETRIES = 6
# Google-native files have no bytes of their own: `get` exports them.
EXPORT = {"application/vnd.google-apps.document": ("application/pdf", ".pdf"),
          "application/vnd.google-apps.spreadsheet":
              ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", ".xlsx"),
          "application/vnd.google-apps.presentation": ("application/pdf", ".pdf"),
          "application/vnd.google-apps.drawing": ("image/png", ".png")}
ID_RE = re.compile(r"^[A-Za-z0-9_-]{20,}$")
URL_RE = re.compile(r"(?:/folders/|/d/|[?&]id=)([A-Za-z0-9_-]{20,})")
JSON = False


def service():
    from google.oauth2 import service_account
    from googleapiclient.discovery import build
    creds = service_account.Credentials.from_service_account_file(KEY, scopes=SCOPES, subject=SUBJECT)
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def out(line, **obj):
    print(json.dumps(obj, ensure_ascii=False) if JSON else line, flush=True)


def link(f):
    return f.get("webViewLink") or ("https://drive.google.com/drive/folders/%s" % f["id"]
                                    if f.get("mimeType") == FOLDER
                                    else "https://drive.google.com/file/d/%s/view" % f["id"])


def parse_ref(ref):
    """-> ('id', id) | ('path', start_folder_id, [parts]). Pure: no network."""
    ref = (ref or "").strip()
    m = URL_RE.search(ref)
    if m:
        return ("id", m.group(1))
    if ID_RE.match(ref) and "/" not in ref and "." not in ref:
        return ("id", ref)
    parts = [p for p in ref.split("/") if p]
    return ("path", "root" if ref.startswith("/") or ref == "" else AGENT_ROOT, parts)


def child(svc, parent, name, folder_only=False):
    q = "name = '%s' and '%s' in parents and trashed = false" % (name.replace("\\", "\\\\").replace("'", "\\'"), parent)
    if folder_only:
        q += " and mimeType = '%s'" % FOLDER
    r = svc.files().list(q=q, fields="files(id,name,mimeType,md5Checksum,size,webViewLink)", pageSize=10,
                         supportsAllDrives=True, includeItemsFromAllDrives=True).execute().get("files", [])
    return r[0] if r else None


def resolve(svc, ref, create=False, want_folder=False):
    """A DEST/SRC -> file metadata dict. create=True makes missing folders along a path."""
    p = parse_ref(ref)
    if p[0] == "id":
        return svc.files().get(fileId=p[1], fields="id,name,mimeType,md5Checksum,size,webViewLink",
                               supportsAllDrives=True).execute()
    _, cur, parts = p
    meta = {"id": cur, "name": "My Drive" if cur == "root" else "agent", "mimeType": FOLDER}
    for i, part in enumerate(parts):
        last = i == len(parts) - 1
        f = child(svc, meta["id"], part, folder_only=want_folder or not last)
        if not f:
            if not create:
                raise SystemExit("gdrive: not found in Drive: %s (no %r in %r)" % (ref, part, meta["name"]))
            f = svc.files().create(body={"name": part, "mimeType": FOLDER, "parents": [meta["id"]]},
                                   fields="id,name,mimeType,webViewLink").execute()
        meta = f
    return meta


def md5(path):
    h = hashlib.md5()
    with open(path, "rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def upload(svc, src, parent, name=None):
    """One file, any size. Returns (metadata, 'uploaded'|'exists')."""
    from googleapiclient.http import MediaFileUpload
    from googleapiclient.errors import HttpError
    name = name or src.name
    have = child(svc, parent, name)
    if have and have.get("md5Checksum") and have["md5Checksum"] == md5(src):
        return have, "exists"
    mime = mimetypes.guess_type(src.name)[0] or "application/octet-stream"
    size = src.stat().st_size
    media = MediaFileUpload(str(src), mimetype=mime, resumable=size > 0, chunksize=CHUNK)
    req = svc.files().create(body={"name": name, "parents": [parent]}, media_body=media,
                             fields="id,name,mimeType,size,md5Checksum,webViewLink", supportsAllDrives=True)
    if size == 0:
        return req.execute(), "uploaded"
    resp, fails = None, 0
    while resp is None:
        try:
            status, resp = req.next_chunk()
            fails = 0
            if status and size > 4 * CHUNK and not JSON:
                print("  %s: %d%%" % (name, int(status.progress() * 100)), file=sys.stderr, flush=True)
        except (HttpError, OSError) as e:
            code = getattr(getattr(e, "resp", None), "status", None)
            if isinstance(e, HttpError) and code not in (408, 429, 500, 502, 503, 504):
                raise
            fails += 1
            if fails > RETRIES:
                raise
            time.sleep(min(60, 2 ** fails))
    if resp.get("md5Checksum") and resp["md5Checksum"] != md5(src):
        raise RuntimeError("uploaded %s but Drive's checksum differs from the local file" % name)
    return resp, "uploaded"


def cmd_put(svc, a):
    srcs = [Path(s).expanduser() for s in a.paths]
    missing = [str(s) for s in srcs if not s.exists()]
    if missing:
        raise SystemExit("gdrive: no such local path: " + ", ".join(missing))
    if a.name and (len(srcs) != 1 or srcs[0].is_dir()):
        raise SystemExit("gdrive: --name needs exactly one file")
    dest = resolve(svc, a.to, create=True, want_folder=True)
    if dest.get("mimeType") != FOLDER:
        raise SystemExit("gdrive: --to must be a folder, %r is a file" % dest.get("name"))
    n_up = n_have = 0
    failed = []

    def one(src, parent, name=None):
        nonlocal n_up, n_have
        try:
            f, how = upload(svc, src, parent, name)
        except Exception as e:                      # keep going: report every failure at the end
            failed.append((str(src), "%s: %s" % (type(e).__name__, str(e)[:200])))
            return
        n_up += how == "uploaded"
        n_have += how == "exists"
        out("%-8s %s  %s" % (how, f["name"], link(f)), status=how, name=f["name"], id=f["id"],
            link=link(f), size=int(f.get("size") or 0), local=str(src))

    def tree(d, parent):
        sub = child(svc, parent, d.name, folder_only=True) or svc.files().create(
            body={"name": d.name, "mimeType": FOLDER, "parents": [parent]}, fields="id").execute()
        for p in sorted(d.iterdir()):
            if p.name.startswith("."):
                continue
            tree(p, sub["id"]) if p.is_dir() else one(p, sub["id"])

    for s in srcs:
        tree(s, dest["id"]) if s.is_dir() else one(s, dest["id"], a.name)
    out("folder: %s  %s" % (dest["name"], link(dest)), folder=dest["name"], id=dest["id"], link=link(dest),
        uploaded=n_up, already_there=n_have, failed=len(failed))
    for src, why in failed:
        errlog.err("gdrive put: %s -> %s failed: %s" % (src, a.to, why))
        print("FAILED   %s  %s" % (src, why), file=sys.stderr)
    return 1 if failed else 0


def listing(svc, folder_id):
    tok = None
    while True:
        r = svc.files().list(q="'%s' in parents and trashed = false" % folder_id, pageToken=tok, pageSize=200,
                             orderBy="folder,name", supportsAllDrives=True, includeItemsFromAllDrives=True,
                             fields="nextPageToken,files(id,name,mimeType,size,modifiedTime,webViewLink)").execute()
        yield from r.get("files", [])
        tok = r.get("nextPageToken")
        if not tok:
            return


def show(f):
    kind = "dir " if f["mimeType"] == FOLDER else "file"
    out("%s %10s  %s  %-50s %s" % (kind, f.get("size", "-"), (f.get("modifiedTime") or "")[:10], f["name"], f["id"]),
        kind=kind.strip(), name=f["name"], id=f["id"], size=int(f.get("size") or 0),
        modified=f.get("modifiedTime"), link=link(f), mime=f["mimeType"])


def cmd_ls(svc, a):
    d = resolve(svc, a.dest or "/")
    if d.get("mimeType") != FOLDER:
        show(d)
        return 0
    for f in listing(svc, d["id"]):
        show(f)
    return 0


def cmd_find(svc, a):
    t = a.text.replace("\\", "\\\\").replace("'", "\\'")
    r = svc.files().list(q="(name contains '%s' or fullText contains '%s') and trashed = false" % (t, t),
                         pageSize=a.limit, supportsAllDrives=True, includeItemsFromAllDrives=True,
                         fields="files(id,name,mimeType,size,modifiedTime,webViewLink)").execute()
    for f in r.get("files", []):
        show(f)
    return 0


def download(svc, f, into):
    from googleapiclient.http import MediaIoBaseDownload
    name = f["name"].replace("/", "_")
    if f["mimeType"] in EXPORT:
        mime, ext = EXPORT[f["mimeType"]]
        req, name = svc.files().export_media(fileId=f["id"], mimeType=mime), name + ("" if name.endswith(ext) else ext)
    elif f["mimeType"].startswith("application/vnd.google-apps."):
        out("skipped  %s (a Google %s has no downloadable form)" % (name, f["mimeType"].rsplit(".", 1)[-1]),
            status="skipped", name=name, id=f["id"])
        return
    else:
        req = svc.files().get_media(fileId=f["id"], supportsAllDrives=True)
    into.mkdir(parents=True, exist_ok=True)
    dst = into / name
    tmp = dst.with_name(dst.name + ".part")
    with open(tmp, "wb") as fh:
        dl, done = MediaIoBaseDownload(fh, req, chunksize=CHUNK), False
        while not done:
            _, done = dl.next_chunk(num_retries=RETRIES)
    tmp.replace(dst)
    out("saved    %s" % dst, status="saved", path=str(dst), id=f["id"], size=dst.stat().st_size)


def cmd_get(svc, a):
    f = resolve(svc, a.src)
    into = Path(a.local or ".").expanduser()

    def walk(folder, where):
        for c in listing(svc, folder["id"]):
            walk(c, where / c["name"].replace("/", "_")) if c["mimeType"] == FOLDER else download(svc, c, where)

    walk(f, into / f["name"].replace("/", "_")) if f["mimeType"] == FOLDER else download(svc, f, into)
    return 0


def cmd_mkdir(svc, a):
    d = resolve(svc, a.dest, create=True, want_folder=True)
    out("folder: %s  %s" % (d["name"], link(d)), folder=d["name"], id=d["id"], link=link(d))
    return 0


def main(argv=None):
    global JSON
    ap = argparse.ArgumentParser(prog="gdrive", description=__doc__.split("\n\n")[0],
                                 epilog="DEST/SRC: a Drive URL or id, /Path from My Drive root, or a path "
                                        "relative to /agent. Full notes: services/drive/README.md")
    ap.add_argument("--json", action="store_true", help="one JSON object per line")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("put", help="upload files or directories, any size")
    p.add_argument("paths", nargs="+"); p.add_argument("--to", required=True, metavar="DEST")
    p.add_argument("--name", help="Drive name for a single file")
    p = sub.add_parser("get", help="download a file or a folder"); p.add_argument("src"); p.add_argument("local", nargs="?")
    p = sub.add_parser("ls", help="list a folder"); p.add_argument("dest", nargs="?")
    p = sub.add_parser("find", help="search names and contents"); p.add_argument("text"); p.add_argument("--limit", type=int, default=25)
    p = sub.add_parser("mkdir", help="create a folder path"); p.add_argument("dest")
    a = ap.parse_args(argv)
    JSON = a.json
    try:
        return {"put": cmd_put, "get": cmd_get, "ls": cmd_ls, "find": cmd_find, "mkdir": cmd_mkdir}[a.cmd](service(), a)
    except SystemExit:
        raise
    except Exception as e:
        errlog.err("gdrive %s failed" % a.cmd, e)
        print("gdrive %s: %s: %s" % (a.cmd, type(e).__name__, str(e)[:400]), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
