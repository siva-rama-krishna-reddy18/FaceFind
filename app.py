"""
FaceFind - event photo finder.

Organizer uploads event photos -> browser detects faces and sends face "fingerprints"
(128-number descriptors) with each photo -> guests scan a QR code, take a selfie,
and get back only the photos they appear in.

Photos can also arrive straight from a Google Drive folder: a background worker
polls each event's folder, hands new photos to the face-scanning sidecar (see
scanner/), and files them automatically - so a camera that uploads to Drive needs
nobody at a laptop.

The guest's selfie never leaves their phone: only its descriptor is sent.
"""
import json
import math
import os
import re
import secrets
import sqlite3
import time
import uuid
from functools import wraps

from flask import Flask, abort, g, jsonify, request, send_from_directory

try:
    from PIL import Image, ImageOps
except ImportError:          # thumbnails are an optimisation, not a requirement
    Image = ImageOps = None

import drive_sync
import google_drive
import scanner_client

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(BASE_DIR, "data"))
PHOTO_DIR = os.path.join(DATA_DIR, "photos")
THUMB_DIR = os.path.join(DATA_DIR, "thumbs")
DB_PATH = os.path.join(DATA_DIR, "facefind.db")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "changeme")
# Lower = stricter. 0.6 is face-api's default; 0.5 gives fewer wrong matches.
MATCH_THRESHOLD = float(os.environ.get("MATCH_THRESHOLD", "0.5"))
ALLOWED_EXT = {".jpg", ".jpeg", ".png", ".webp"}
# Grid tiles are ~100-160 CSS px, so 400px stays crisp on a 3x phone screen while
# being a fraction of the bytes. Guests were downloading full-size photos to fill
# thumbnails, which is what made results feel slow to appear.
THUMB_MAX = int(os.environ.get("THUMB_MAX", "400"))
# Set to 0 to run a web process that serves pages but does no Drive polling.
SYNC_ENABLED = os.environ.get("SYNC_ENABLED", "1") != "0"

os.makedirs(PHOTO_DIR, exist_ok=True)
os.makedirs(THUMB_DIR, exist_ok=True)
app = Flask(__name__, static_folder="static", static_url_path="/static")
app.config["MAX_CONTENT_LENGTH"] = 40 * 1024 * 1024  # 40 MB per upload


# ---------------------------------------------------------------- database
def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY,
            slug TEXT UNIQUE NOT NULL,
            name TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS photos (
            id INTEGER PRIMARY KEY,
            event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
            filename TEXT NOT NULL,
            original_name TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS faces (
            id INTEGER PRIMARY KEY,
            photo_id INTEGER NOT NULL REFERENCES photos(id) ON DELETE CASCADE,
            descriptor TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_photos_event ON photos(event_id);
        CREATE INDEX IF NOT EXISTS idx_faces_photo ON faces(photo_id);

        -- One organizer, one connected Google account, so a single pinned row.
        CREATE TABLE IF NOT EXISTS google_account (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            email TEXT,
            refresh_token TEXT NOT NULL,
            access_token TEXT,
            expires_at REAL,
            connected_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        -- Short-lived CSRF tokens for the OAuth round trip.
        CREATE TABLE IF NOT EXISTS oauth_state (
            state TEXT PRIMARY KEY,
            created_at REAL NOT NULL
        );
        -- Lets exactly one process own Drive polling (see drive_sync).
        CREATE TABLE IF NOT EXISTS sync_lease (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            owner TEXT,
            heartbeat REAL
        );
        """
    )
    # source_key = "name|size|modified" of the original file, so folder-watching never uploads twice
    cols = [r[1] for r in conn.execute("PRAGMA table_info(photos)")]
    if "source_key" not in cols:
        conn.execute("ALTER TABLE photos ADD COLUMN source_key TEXT")

    # Per-event Google Drive binding.
    ecols = [r[1] for r in conn.execute("PRAGMA table_info(events)")]
    for name, decl in (
        ("drive_folder_id", "TEXT"),
        ("drive_folder_name", "TEXT"),
        ("drive_enabled", "INTEGER DEFAULT 0"),
        ("drive_last_check", "TEXT"),
        ("drive_last_error", "TEXT"),
    ):
        if name not in ecols:
            conn.execute(f"ALTER TABLE events ADD COLUMN {name} {decl}")

    # Two processes racing on the same Drive file must not both file a photo.
    # NULL source_keys stay distinct in SQLite, so browser uploads are unaffected.
    try:
        conn.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS idx_photos_source
               ON photos(event_id, source_key) WHERE source_key IS NOT NULL"""
        )
    except sqlite3.OperationalError as exc:
        print(f"NOTE: could not add the duplicate-photo index ({exc}).")

    conn.commit()
    conn.close()


init_db()


# ---------------------------------------------------------------- helpers
def require_admin(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        supplied = request.headers.get("X-Admin-Password", "")
        if not secrets.compare_digest(supplied, ADMIN_PASSWORD):
            return jsonify(error="Wrong admin password"), 401
        return fn(*args, **kwargs)
    return wrapper


def get_event(slug):
    row = db().execute("SELECT * FROM events WHERE slug = ?", (slug,)).fetchone()
    if row is None:
        abort(404)
    return row


def valid_descriptor(d):
    return (
        isinstance(d, list)
        and len(d) == 128
        and all(isinstance(x, (int, float)) and math.isfinite(x) for x in d)
    )


def distance(a, b):
    return math.sqrt(sum((x - y) ** 2 for x, y in zip(a, b)))


SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def safe_filename(filename):
    """Stored names are uuid hex + extension. Anything else is not ours."""
    if not SAFE_NAME.match(filename) or ".." in filename:
        abort(404)
    return filename


def build_thumb(slug, filename):
    """Cached downscaled copy for grid tiles. None if one cannot be produced."""
    if Image is None:
        return None
    src = os.path.join(PHOTO_DIR, slug, filename)
    dst = os.path.join(THUMB_DIR, slug, os.path.splitext(filename)[0] + ".jpg")
    try:
        if os.path.exists(dst) and os.path.getmtime(dst) >= os.path.getmtime(src):
            return dst
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with Image.open(src) as im:
            im = ImageOps.exif_transpose(im)      # honour phone/camera rotation
            im.thumbnail((THUMB_MAX, THUMB_MAX), Image.LANCZOS)
            im = im.convert("RGB")
            tmp = dst + ".tmp"
            im.save(tmp, "JPEG", quality=78, optimize=True, progressive=True)
        os.replace(tmp, dst)                      # never serve a half-written file
        return dst
    except (OSError, ValueError):
        return None


def slugify(name):
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "event"
    return f"{base}-{secrets.token_hex(3)}"


# The worker hands imported photos to build_thumb, so it starts only once the
# helpers above are defined.
drive_sync.configure(DB_PATH, PHOTO_DIR, ALLOWED_EXT, build_thumb)
if SYNC_ENABLED:
    drive_sync.start_background()


# ---------------------------------------------------------------- pages
@app.get("/")
def home():
    return send_from_directory(app.static_folder, "admin.html")


@app.get("/admin")
def admin_page():
    return send_from_directory(app.static_folder, "admin.html")


@app.get("/e/<slug>")
def guest_page(slug):
    get_event(slug)
    return send_from_directory(app.static_folder, "guest.html")


@app.get("/photos/<slug>/<filename>")
def serve_photo(slug, filename):
    get_event(slug)
    download = request.args.get("download") == "1"
    # Filenames are uuids, so a stored photo never changes: cache it hard.
    res = send_from_directory(
        os.path.join(PHOTO_DIR, slug), filename,
        as_attachment=download, max_age=31536000,
    )
    res.cache_control.public = True
    return res


@app.get("/thumbs/<slug>/<filename>")
def serve_thumb(slug, filename):
    """Small copy for grids. Falls back to the full photo if one cannot be made."""
    get_event(slug)
    safe_filename(filename)
    path = build_thumb(slug, filename)
    if path is None:
        return serve_photo(slug, filename)
    res = send_from_directory(
        os.path.dirname(path), os.path.basename(path), max_age=31536000
    )
    res.cache_control.public = True
    return res


# ---------------------------------------------------------------- admin API
@app.post("/api/admin/check")
@require_admin
def admin_check():
    return jsonify(ok=True)


@app.get("/api/admin/events")
@require_admin
def list_events():
    rows = db().execute(
        """SELECT e.slug, e.name, e.created_at, e.drive_folder_name, e.drive_enabled,
                  (SELECT COUNT(*) FROM photos p WHERE p.event_id = e.id) AS photo_count
           FROM events e ORDER BY e.id DESC"""
    ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.post("/api/admin/events")
@require_admin
def create_event():
    name = (request.get_json(silent=True) or {}).get("name", "").strip()
    if not name:
        return jsonify(error="Event name is required"), 400
    slug = slugify(name)
    db().execute("INSERT INTO events (slug, name) VALUES (?, ?)", (slug, name[:120]))
    db().commit()
    os.makedirs(os.path.join(PHOTO_DIR, slug), exist_ok=True)
    return jsonify(slug=slug, name=name)


@app.delete("/api/admin/events/<slug>")
@require_admin
def delete_event(slug):
    ev = get_event(slug)
    folder = os.path.join(PHOTO_DIR, slug)
    thumbs = os.path.join(THUMB_DIR, slug)
    for row in db().execute("SELECT filename FROM photos WHERE event_id = ?", (ev["id"],)):
        for path in (
            os.path.join(folder, row["filename"]),
            os.path.join(thumbs, os.path.splitext(row["filename"])[0] + ".jpg"),
        ):
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
    db().execute("DELETE FROM events WHERE id = ?", (ev["id"],))
    db().commit()
    return jsonify(ok=True)


@app.get("/api/admin/events/<slug>/photos")
@require_admin
def list_photos(slug):
    ev = get_event(slug)
    rows = db().execute(
        """SELECT p.id, p.filename, p.original_name, p.source_key,
                  (SELECT COUNT(*) FROM faces f WHERE f.photo_id = p.id) AS face_count
           FROM photos p WHERE p.event_id = ? ORDER BY p.id DESC""",
        (ev["id"],),
    ).fetchall()
    return jsonify(
        [dict(r, url=f"/photos/{slug}/{r['filename']}",
                 thumb=f"/thumbs/{slug}/{r['filename']}") for r in rows]
    )


@app.post("/api/admin/events/<slug>/photos")
@require_admin
def upload_photo(slug):
    ev = get_event(slug)
    file = request.files.get("photo")
    if file is None or not file.filename:
        return jsonify(error="No photo uploaded"), 400
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in ALLOWED_EXT:
        return jsonify(error=f"Unsupported file type {ext}"), 400
    # The dashboard scans faces in the browser and posts the descriptors with the
    # photo. A caller that cannot (a script, curl) may omit "faces" entirely and let
    # the sidecar do it, which is the same model and so the same embedding space.
    if "faces" in request.form:
        try:
            faces = json.loads(request.form.get("faces", "[]"))
        except json.JSONDecodeError:
            return jsonify(error="Bad face data"), 400
        if not isinstance(faces, list) or not all(valid_descriptor(f) for f in faces):
            return jsonify(error="Bad face data"), 400
        scanned_by = "browser"
    else:
        file.stream.seek(0)
        blob = file.stream.read()
        file.stream.seek(0)
        try:
            faces = scanner_client.scan(blob)
        except scanner_client.ScannerUnavailable as exc:
            return jsonify(error=f"Could not scan this photo: {exc}"), 503
        scanned_by = "server"

    source_key = request.form.get("source_key", "")[:300]
    if source_key:
        dup = db().execute(
            "SELECT id FROM photos WHERE event_id = ? AND source_key = ?", (ev["id"], source_key)
        ).fetchone()
        if dup:
            return jsonify(id=dup["id"], faces=None, duplicate=True)

    filename = f"{uuid.uuid4().hex}{ext}"
    folder = os.path.join(PHOTO_DIR, slug)
    os.makedirs(folder, exist_ok=True)
    file.save(os.path.join(folder, filename))
    build_thumb(slug, filename)   # so the first guest to match does not wait for it

    cur = db().execute(
        "INSERT INTO photos (event_id, filename, original_name, source_key) VALUES (?, ?, ?, ?)",
        (ev["id"], filename, file.filename[:200], request.form.get("source_key", "")[:300] or None),
    )
    photo_id = cur.lastrowid
    db().executemany(
        "INSERT INTO faces (photo_id, descriptor) VALUES (?, ?)",
        [(photo_id, json.dumps([round(x, 6) for x in f])) for f in faces],
    )
    db().commit()
    return jsonify(id=photo_id, faces=len(faces), scanned_by=scanned_by)


@app.delete("/api/admin/photos/<int:photo_id>")
@require_admin
def delete_photo(photo_id):
    row = db().execute(
        """SELECT p.filename, e.slug FROM photos p JOIN events e ON e.id = p.event_id
           WHERE p.id = ?""",
        (photo_id,),
    ).fetchone()
    if row is None:
        abort(404)
    for path in (
        os.path.join(PHOTO_DIR, row["slug"], row["filename"]),
        os.path.join(THUMB_DIR, row["slug"], os.path.splitext(row["filename"])[0] + ".jpg"),
    ):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
    db().execute("DELETE FROM photos WHERE id = ?", (photo_id,))
    db().commit()
    return jsonify(ok=True)


# ------------------------------------------------------- Google Drive (admin)
def _drive_state(ev):
    return {
        "folder_id": ev["drive_folder_id"],
        "folder_name": ev["drive_folder_name"],
        "enabled": bool(ev["drive_enabled"]),
        "last_check": ev["drive_last_check"],
        "last_error": ev["drive_last_error"],
    }


@app.get("/api/admin/google/status")
@require_admin
def google_status():
    ready, detail = scanner_client.status()
    row = drive_sync.get_account(db())
    return jsonify(
        configured=google_drive.configured(),
        connected=row is not None,
        email=row["email"] if row else None,
        redirect_uri=google_drive.REDIRECT_URI,
        scanner_ready=ready,
        scanner_detail=detail,
        sync_enabled=SYNC_ENABLED,
        sync_interval=drive_sync.SYNC_INTERVAL,
    )


@app.post("/api/admin/google/auth-url")
@require_admin
def google_auth_url():
    if not google_drive.configured():
        return jsonify(
            error="This server has no Google credentials. Set GOOGLE_CLIENT_ID and "
                  "GOOGLE_CLIENT_SECRET, then restart FaceFind."
        ), 400
    # The callback arrives as a plain browser redirect with no admin header, so this
    # single-use state token is what proves the round trip started here.
    state = secrets.token_urlsafe(32)
    db().execute("DELETE FROM oauth_state WHERE created_at < ?", (time.time() - 600,))
    db().execute("INSERT INTO oauth_state (state, created_at) VALUES (?, ?)", (state, time.time()))
    db().commit()
    return jsonify(url=google_drive.auth_url(state))


def _callback_page(title, message, ok=True):
    accent = "#6ee7b7" if ok else "#ff8a8a"
    return (
        f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title><style>
 html,body{{height:100%;margin:0;background:#0a0706;color:#fbf6f4;
   font:16px/1.6 system-ui,-apple-system,"Segoe UI",sans-serif;
   display:grid;place-items:center;text-align:center;padding:24px}}
 .c{{max-width:30rem}} h1{{font-size:1.4rem;margin:0 0 .5rem;color:{accent}}}
 p{{color:#ded2cd;margin:0 0 1rem}} small{{color:#a99a95}}
</style></head><body><div class="c">
 <h1>{title}</h1><p>{message}</p>
 <small>You can close this tab and go back to FaceFind.</small>
</div><script>setTimeout(function(){{window.close()}},2500)</script></body></html>""",
        200,
        {"Content-Type": "text/html; charset=utf-8"},
    )


@app.get("/api/admin/google/callback")
def google_callback():
    # Not admin-gated: Google redirects the browser here with no custom headers.
    # The one-time state token below is the check that matters.
    if request.args.get("error"):
        return _callback_page("Not connected", "Google reported: "
                              + re.sub(r"[^A-Za-z0-9_ .-]", "", request.args["error"])[:80], ok=False)
    code, state = request.args.get("code", ""), request.args.get("state", "")
    row = db().execute("SELECT state FROM oauth_state WHERE state = ?", (state,)).fetchone()
    if not code or row is None:
        return _callback_page("Not connected",
                              "That sign-in link was already used or has expired. "
                              "Start again from the dashboard.", ok=False)
    db().execute("DELETE FROM oauth_state WHERE state = ?", (state,))
    db().commit()

    try:
        tok = google_drive.exchange_code(code)
    except google_drive.DriveError as exc:
        return _callback_page("Not connected", str(exc), ok=False)
    if not tok.get("refresh_token"):
        return _callback_page(
            "Not connected",
            "Google did not return a refresh token, so FaceFind cannot keep checking "
            "the folder. Remove FaceFind at myaccount.google.com/permissions and try again.",
            ok=False,
        )

    email = google_drive.account_email(tok.get("access_token"))
    drive_sync.save_account(db(), email, tok["refresh_token"],
                            tok.get("access_token"), tok.get("expires_in"))
    return _callback_page("Google Drive connected",
                          f"FaceFind can now read folders in {email or 'your Drive'}.")


@app.post("/api/admin/google/disconnect")
@require_admin
def google_disconnect():
    drive_sync.clear_account(db())
    return jsonify(ok=True)


@app.get("/api/admin/events/<slug>/drive")
@require_admin
def get_event_drive(slug):
    return jsonify(_drive_state(get_event(slug)))


@app.post("/api/admin/events/<slug>/drive")
@require_admin
def set_event_drive(slug):
    ev = get_event(slug)
    body = request.get_json(silent=True) or {}
    folder_id = google_drive.folder_id_from(body.get("folder", ""))
    if not folder_id:
        return jsonify(error="That does not look like a Google Drive folder link."), 400
    if drive_sync.get_account(db()) is None:
        return jsonify(error="Connect a Google account first."), 400

    try:
        token = drive_sync.access_token(db())
        name = google_drive.folder_name(token, folder_id)
    except google_drive.DriveError as exc:
        return jsonify(error=str(exc)), 400

    db().execute(
        """UPDATE events SET drive_folder_id = ?, drive_folder_name = ?,
                             drive_enabled = 1, drive_last_error = NULL
           WHERE id = ?""",
        (folder_id, name, ev["id"]),
    )
    db().commit()
    return jsonify(_drive_state(get_event(slug)))


@app.delete("/api/admin/events/<slug>/drive")
@require_admin
def clear_event_drive(slug):
    ev = get_event(slug)
    db().execute(
        """UPDATE events SET drive_folder_id = NULL, drive_folder_name = NULL,
                             drive_enabled = 0, drive_last_error = NULL
           WHERE id = ?""",
        (ev["id"],),
    )
    db().commit()
    return jsonify(ok=True)


@app.post("/api/admin/events/<slug>/drive/sync")
@require_admin
def sync_event_drive(slug):
    """Check the folder right now instead of waiting for the next poll."""
    ev = get_event(slug)
    if not ev["drive_folder_id"]:
        return jsonify(error="No Drive folder is linked to this event."), 400
    ready, detail = scanner_client.status()
    if not ready:
        return jsonify(error=f"The face scanner is not available: {detail}"), 503
    try:
        token = drive_sync.access_token(db())
        imported, skipped, faces = drive_sync.import_event(db(), ev, token)
    except (google_drive.DriveError, scanner_client.ScannerUnavailable) as exc:
        db().execute("UPDATE events SET drive_last_error = ? WHERE id = ?", (str(exc), ev["id"]))
        db().commit()
        return jsonify(error=str(exc)), 502
    db().execute(
        "UPDATE events SET drive_last_check = ?, drive_last_error = NULL WHERE id = ?",
        (time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()), ev["id"]),
    )
    db().commit()
    return jsonify(imported=imported, skipped=skipped, faces=faces, **_drive_state(get_event(slug)))


# ---------------------------------------------------------------- guest API
@app.get("/api/events/<slug>")
def event_info(slug):
    ev = get_event(slug)
    count = db().execute(
        "SELECT COUNT(*) AS n FROM photos WHERE event_id = ?", (ev["id"],)
    ).fetchone()["n"]
    # The guest page uses this to say "Searching 248 photos" instead of a vague wait.
    return jsonify(name=ev["name"], photo_count=count)


@app.post("/api/events/<slug>/match")
def match(slug):
    ev = get_event(slug)
    descriptor = (request.get_json(silent=True) or {}).get("descriptor")
    if not valid_descriptor(descriptor):
        return jsonify(error="Bad face data"), 400

    best = {}  # photo_id -> (distance, filename)
    rows = db().execute(
        """SELECT f.photo_id, f.descriptor, p.filename FROM faces f
           JOIN photos p ON p.id = f.photo_id WHERE p.event_id = ?""",
        (ev["id"],),
    )
    for r in rows:
        d = distance(descriptor, json.loads(r["descriptor"]))
        if d <= MATCH_THRESHOLD and (r["photo_id"] not in best or d < best[r["photo_id"]][0]):
            best[r["photo_id"]] = (d, r["filename"])

    results = sorted(best.values(), key=lambda t: t[0])
    return jsonify(
        event=ev["name"],
        photos=[
            {
                "url": f"/photos/{slug}/{fn}",
                "thumb": f"/thumbs/{slug}/{fn}",
                "score": round(1 - d, 3),
            }
            for d, fn in results
        ],
    )


if __name__ == "__main__":
    if ADMIN_PASSWORD == "changeme":
        print("WARNING: set the ADMIN_PASSWORD environment variable before going live.")
    ready, detail = scanner_client.status()
    print(f"face scanner: {detail}"
          + ("" if ready else "  (start it with: cd scanner && npm start)"))
    if not google_drive.configured():
        print("Google Drive: not configured (set GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET to enable)")
    else:
        print(f"Google Drive: ready, redirect URI {google_drive.REDIRECT_URI}")
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=False)
