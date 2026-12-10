#!/usr/bin/env python3
"""mo.lan/yoto -- pick stories off a playlist in the order you tap them, then play them on the Yoto.

    GET  /                       the picker (index.html)
    GET  /api/playlists          the family's own MYO playlists (store cards and twins left out)
    GET  /api/playlist/<cardId>  its chapters, each with an image url
    GET  /api/img/<name>         a cover, downscaled once and cached
    GET  /stats                  what has been played, when, how often (stats.html)
    GET  /api/stats?days=N[&player=<deviceId>]  its data (playlog.stats; N=0 is everything;
                                 player defaults to the main one, YOTO_DEVICE_ID)
    POST /api/playlog            one play-state change, pushed by Home Assistant (10.10.10.7 only)
    POST /api/play               {card, keys[], volume, sleep, rest}  -> myo.queue(), bard's routine
    POST /api/stop               stop the player

Playback is myo.queue(): the SAME function bard runs, so the page and the agent cannot drift apart.
It never reorders the playlist a child knows; it reorders that playlist's "(shuffle)" twin.

Served by Caddy on the web box at /yoto/ (prefix stripped) behind Authelia; the nftables gate in
this directory admits only the web box's isolated leg to the port.
"""
import hashlib, io, json, os, sys, threading, time, urllib.parse
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE.parents[1] / "lib"))
import yoto, myo, errlog, playlog
from reader_cover import READER_OF          # which family member reads each home-recording playlist

PORT = int(os.environ.get("YOTO_WEB_PORT", "8030"))
COVERS = Path(os.environ.get("YOTO_COVERS", str(Path.home() / ".local/share/moprox/yoto/covers")))
THUMBS = COVERS / ".thumbs"
# The icon set (same mo "M" + corner glyph as mo/search and mo/mail, here a Y) and the PWA manifest.
STATIC = {"/reader-mikael.png": "image/png", "/reader-akiko.png": "image/png",
          "/icon.svg": "image/svg+xml", "/icon-yoto-180.png": "image/png", "/icon-yoto-512.png": "image/png",
          "/apple-touch-icon.png": "image/png", "/mo-yoto.webmanifest": "application/manifest+json"}
HA_ADDRS = {"10.10.10.7", "127.0.0.1"}   # Home Assistant's agent-subnet leg; loopback for tests
ORIGINS = {"https://mo.lan", "http://127.0.0.1:%d" % PORT, "http://localhost:%d" % PORT}
SYNC_EVERY = 15 * 60                  # background pull from HA; HA's own recorder keeps only ~10 days
SYNC_FRESH = 60                       # a page load re-syncs if the last pull is older than this
_sync = {"at": 0, "error": None}
PLAY_LOCK = threading.Lock()          # one play at a time: two taps racing would interleave orders
_unknown = set()                      # unmatched players already reported
_cache = {}                           # small TTL cache: the library barely changes


def cached(key, ttl, fn):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    val = fn()
    _cache[key] = (time.time(), val)
    return val


def library():
    tok = yoto.token()
    lib = myo.req("GET", "/card/family/library", tok)
    cards = lib.get("cards") or lib
    rows = [(c.get("card") or c) for c in (cards.values() if isinstance(cards, dict) else cards)]
    # twins and queue()'s one-shot play cards are plumbing, not playlists a person picks
    twins = {v for k, v in yoto.env().items() if k.startswith("YOTO_TWIN_")} | set(myo.adhoc_cards())
    me = next((r.get("userId") for r in rows if r.get("cardId") in twins), None)
    out = []
    for r in rows:
        # Own MYO playlists only: store cards (userId "yoto") cannot be reordered, and twins are an
        # implementation detail -- the child picks the playlist she knows.
        if r.get("cardId") in twins or r.get("userId") == "yoto" or (me and r.get("userId") != me):
            continue
        cover = ((r.get("metadata") or {}).get("cover") or {}).get("imageL")
        out.append({"cardId": r["cardId"], "title": (r.get("title") or "").strip(),
                    "cover": cover if cover and cover.startswith("https://") else None})
    return out


def local_cover(title):
    p = COVERS / (title.strip() + ".jpg")
    return p if p.exists() else None


def playlist(cid):
    # /card, not /content, for DISPLAY: it resolves chapter icons to fetchable https URLs (/content
    # has them as yoto:#<sha>). Nothing read here is ever POSTed back -- queue() re-reads /content.
    tok = yoto.token()
    d = myo.req("GET", "/card/" + cid, tok)
    card = d.get("card") or d
    cover = ((card.get("metadata") or {}).get("cover") or {}).get("imageL")
    chs = []
    for ch in (card.get("content") or {}).get("chapters") or []:
        t = (ch.get("title") or "").strip()
        icon = (ch.get("display") or {}).get("icon16x16")
        img, kind = None, None
        if local_cover(t):
            # ?v=mtime: /api/img is cached for a week, so a replaced cover needs a new URL to show
            img = "api/img/%s?v=%d" % (urllib.parse.quote(t + ".jpg"), local_cover(t).stat().st_mtime)
            kind = "cover"
        elif icon and icon.startswith("https://"):
            img, kind = icon, "icon"          # 16x16 pixel art; the page scales it up pixelated
        elif cover and cover.startswith("https://"):
            img, kind = cover, "cardcover"
        chs.append({"key": ch.get("key"), "title": t, "img": img, "kind": kind,
                    "duration": ch.get("duration") or sum((tr.get("duration") or 0) for tr in ch.get("tracks") or [])})
    return {"cardId": cid, "title": (card.get("title") or "").strip(), "chapters": chs,
            "reader": READER_OF.get(cid)}


def main_player():
    return yoto.env()["YOTO_DEVICE_ID"]


def devices():
    """The account's players, [{deviceId, name, ...}], refreshed hourly."""
    return cached("devices", 3600, lambda: yoto.get("/device-v2/devices/mine", yoto.token()).get("devices") or [])


def player_of(p):
    """Which player a pushed HA change came from, as a deviceId. HA's automation sends the device
    registry's identifiers and name for the media_player (packages/yoto_playlog.yaml). An identifier
    that IS a deviceId wins; else the name is matched against the account's players. A push from
    before HA sent either is the main player's: until 2026-10-23 there was no other."""
    ids = {str(x) for i in (p.get("identifiers") or []) for x in (i if isinstance(i, (list, tuple)) else [i])}
    if not ids and not p.get("player_name"):
        return main_player()
    for fresh in (False, True):                 # a player added within the hour is not cached yet
        if fresh:
            _cache.pop("devices", None)
        devs = devices()
        for d in devs:
            if d.get("deviceId") in ids:
                return d["deviceId"]
        for d in devs:
            if p.get("player_name") and (d.get("name") or "").strip().lower() == p["player_name"].strip().lower():
                return d["deviceId"]
    # Kept, not refused: under its own key it cannot pollute the main player's stats, and the rows
    # can be re-attributed by hand once the mapping is known. Logged once per key.
    key = "unknown:" + (p.get("player_name") or ",".join(sorted(ids)) or "?")
    if key not in _unknown:
        _unknown.add(key)
        errlog.warn("yoto-web: playlog push from a Yoto not on the account: %s / %s" % (sorted(ids), p.get("player_name")))
    return key


def sync_playlog():
    """Optional backfill from HA's REST history (only with a token; HA normally pushes), plus a
    snapshot of every player's day/night settings for the night map. Never raises; the page shows
    the error instead."""
    try:
        for d in devices():
            cfg = yoto.get("/device-v2/%s/config" % d["deviceId"], yoto.token())
            if playlog.record_config((cfg.get("device") or cfg).get("config") or cfg, d["deviceId"], main_player()):
                print("playlog: %s day/night settings changed, recorded" % d.get("name"), flush=True)
    except Exception as e:
        errlog.err("yoto-web: Yoto config snapshot", e)
    try:
        # Chapter title -> card, for chapters HA never names an album for (playlog._attribution).
        # Hourly: one request per playlist, and playlists change a few times a week at most.
        cached("card_chapters", 3600, lambda: playlog.record_chapters(
            [(ch["title"], pl["title"]) for card in library() for pl in [playlist(card["cardId"])]
             for ch in pl["chapters"]]))
    except Exception as e:
        errlog.err("yoto-web: reading the library's chapter lists", e)
    try:
        playlog.sync()
        _sync["error"] = None
    except Exception as e:
        if str(e) != _sync["error"]:                 # once per distinct error, not every 15 min
            errlog.err("yoto-web playlog sync", e)
        _sync["error"] = str(e)
    _sync["at"] = time.time()


def sync_loop():
    while True:
        sync_playlog()
        time.sleep(SYNC_EVERY)


def stats(days, player=None):
    if time.time() - _sync["at"] > SYNC_FRESH:
        sync_playlog()
    main = main_player()
    have = playlog.players(main)
    # every player on the account is offered once it has a row; the main one always
    out = playlog.stats(days, player or main, main)
    out["sync_error"] = _sync["error"]
    out["player"] = player or main
    out["players"] = [{"id": d["deviceId"], "name": d.get("name") or d["deviceId"],
                       "mini": d.get("formFactor") == "mini", "main": d["deviceId"] == main,
                       "online": d.get("online"), "rows": have.get(d["deviceId"], 0)}
                      for d in devices() if d["deviceId"] == main or have.get(d["deviceId"])]
    return out


def thumb(name):
    src = COVERS / name
    if src.parent != COVERS or not src.exists():
        return None
    THUMBS.mkdir(parents=True, exist_ok=True)
    out = THUMBS / (hashlib.sha1(name.encode()).hexdigest() + ".jpg")
    if not out.exists() or out.stat().st_mtime < src.stat().st_mtime:
        from PIL import Image
        im = Image.open(src).convert("RGB")
        im.thumbnail((600, 900))
        buf = io.BytesIO(); im.save(buf, "JPEG", quality=82, optimize=True)
        tmp = out.with_suffix(".tmp"); tmp.write_bytes(buf.getvalue()); os.replace(tmp, out)
    return out.read_bytes()


class H(BaseHTTPRequestHandler):
    server_version = "yoto-web"

    def log_message(self, fmt, *a):          # journald gets requests at info, errors via errlog
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % a))

    def send(self, code, body, ctype="application/json", cache=None):
        b = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", cache or "no-cache")
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        try:
            if path in ("/", "/index.html"):
                return self.send(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
            if path in ("/stats", "/stats.html"):
                return self.send(200, (HERE / "stats.html").read_bytes(), "text/html; charset=utf-8")
            if path == "/api/stats":
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                days = max(0, min(3650, int((q.get("days") or ["30"])[0])))
                player = (q.get("player") or [""])[0]
                if player and player not in {d["deviceId"] for d in devices()}:
                    return self.send(404, {"error": "no such player"})
                return self.send(200, stats(days, player or None))
            if path in STATIC:
                return self.send(200, (HERE / path[1:]).read_bytes(), STATIC[path], "max-age=86400")
            if path == "/api/playlists":
                return self.send(200, cached("lib", 60, library))
            if path.startswith("/api/playlist/"):
                cid = path.rsplit("/", 1)[1]
                return self.send(200, cached("pl:" + cid, 30, lambda: playlist(cid)))
            if path.startswith("/api/img/"):
                b = thumb(urllib.parse.unquote(path[len("/api/img/"):]))
                return self.send(200, b, "image/jpeg", "max-age=604800") if b else self.send(404, {"error": "no image"})
            return self.send(404, {"error": "not found"})
        except SystemExit as e:              # myo.req exits on an HTTP error from Yoto
            errlog.err("yoto-web GET %s" % path, e)
            return self.send(502, {"error": str(e)[:300]})
        except Exception as e:
            errlog.err("yoto-web GET %s" % path, e, trace=True)
            return self.send(500, {"error": "%s: %s" % (type(e).__name__, e)})

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/playlog":
            # Pushed by HA (private-config-ha packages/yoto_playlog.yaml), which sends no Origin. The
            # source address is the credential: the nftables gate admits HA only for this, and
            # this refuses anyone else who got past it.
            if self.client_address[0] not in HA_ADDRS:
                return self.send(403, {"error": "not Home Assistant"})
            try:
                n = int(self.headers.get("Content-Length") or 0)
                p = json.loads(self.rfile.read(n))
                return self.send(200, {"stored": playlog.record(p, player_of(p), main_player())})
            except Exception as e:
                errlog.err("yoto-web POST /api/playlog", e)
                return self.send(400, {"error": "%s: %s" % (type(e).__name__, e)})
        # A write from another origin is refused: Authelia's cookie would otherwise ride along on a
        # cross-site form post and start the children's speaker.
        if self.headers.get("Origin") not in ORIGINS:
            return self.send(403, {"error": "bad origin"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(n) or b"{}") if n else {}
            if path == "/api/play":
                vol = req.get("volume")
                vol = None if vol is None else max(0, min(8, int(vol)))
                sleep = max(0, min(4 * 3600, int(req.get("sleep", 2700))))
                rest = req.get("rest") if req.get("rest") in ("shuffle", "order", "none") else "shuffle"
                keys = [str(k) for k in (req.get("keys") or [])][:100]
                if not PLAY_LOCK.acquire(timeout=30):
                    return self.send(409, {"error": "another play is still starting"})
                try:
                    t0 = time.monotonic()
                    out = myo.queue(str(req["card"]), keys, vol, sleep, rest)
                    out["seconds"] = round(time.monotonic() - t0, 2)
                finally:
                    PLAY_LOCK.release()
                return self.send(200, out)
            if path == "/api/stop":
                with yoto.Link(yoto.token(), yoto.env()["YOTO_DEVICE_ID"]) as link:
                    link.send("card/stop")
                return self.send(200, {"ok": True})
            return self.send(404, {"error": "not found"})
        except SystemExit as e:
            errlog.err("yoto-web POST %s" % path, e)
            return self.send(502, {"error": str(e)[:300]})
        except Exception as e:
            errlog.err("yoto-web POST %s" % path, e, trace=True)
            return self.send(500, {"error": "%s: %s" % (type(e).__name__, e)})


if __name__ == "__main__":
    threading.Thread(target=sync_loop, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), H)
    print("yoto-web on :%d, covers from %s" % (PORT, COVERS), flush=True)
    srv.serve_forever()
