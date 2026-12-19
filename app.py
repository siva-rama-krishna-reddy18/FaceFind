"""
FaceFind - event photo finder.

Organizer uploads event photos -> browser detects faces and sends face "fingerprints"
(128-number descriptors) with each photo -> guests scan a QR code, take a selfie,
and get back only the photos they appear in.

The guest's selfie never leaves their phone: only its descriptor is sent.
"""
import json
import math
import os
import re
import secrets
import sqlite3
import uuid
from functools import wraps

from flask import Flask, abort, g, jsonify, request, send_from_directory

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(BASE_DIR, "data"))
PHOTO_DIR = os.path.join(DATA_DIR, "photos")
DB_PATH = os.path.join(DATA_DIR, "facefind.db")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "changeme")
# Lower = stricter. 0.6 is face-api's default; 0.5 gives fewer wrong matches.
MATCH_THRESHOLD = float(os.environ.get("MATCH_THRESHOLD", "0.5"))
ALLOWED_EXT = {".jpg", ".jpeg", ".png", ".webp"}

os.makedirs(PHOTO_DIR, exist_ok=True)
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
        """
    )
    # source_key = "name|size|modified" of the original file, so folder-watching never uploads twice
    cols = [r[1] for r in conn.execute("PRAGMA table_info(photos)")]
    if "source_key" not in cols:
        conn.execute("ALTER TABLE photos ADD COLUMN source_key TEXT")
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


def slugify(name):
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "event"
    return f"{base}-{secrets.token_hex(3)}"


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
    return send_from_directory(
        os.path.join(PHOTO_DIR, slug), filename, as_attachment=download
    )


# ---------------------------------------------------------------- admin API
@app.post("/api/admin/check")
@require_admin
def admin_check():
    return jsonify(ok=True)


@app.get("/api/admin/events")
@require_admin
def list_events():
    rows = db().execute(
        """SELECT e.slug, e.name, e.created_at,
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
    for row in db().execute("SELECT filename FROM photos WHERE event_id = ?", (ev["id"],)):
        try:
            os.remove(os.path.join(folder, row["filename"]))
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
        [dict(r, url=f"/photos/{slug}/{r['filename']}") for r in rows]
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
    try:
        faces = json.loads(request.form.get("faces", "[]"))
    except json.JSONDecodeError:
        return jsonify(error="Bad face data"), 400
    if not isinstance(faces, list) or not all(valid_descriptor(f) for f in faces):
        return jsonify(error="Bad face data"), 400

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
    return jsonify(id=photo_id, faces=len(faces))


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
    try:
        os.remove(os.path.join(PHOTO_DIR, row["slug"], row["filename"]))
    except FileNotFoundError:
        pass
    db().execute("DELETE FROM photos WHERE id = ?", (photo_id,))
    db().commit()
    return jsonify(ok=True)


# ---------------------------------------------------------------- guest API
@app.get("/api/events/<slug>")
def event_info(slug):
    ev = get_event(slug)
    return jsonify(name=ev["name"])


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
            {"url": f"/photos/{slug}/{fn}", "score": round(1 - d, 3)}
            for d, fn in results
        ],
    )


if __name__ == "__main__":
    if ADMIN_PASSWORD == "changeme":
        print("WARNING: set the ADMIN_PASSWORD environment variable before going live.")
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=False)
