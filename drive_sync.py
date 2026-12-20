"""
Background Google Drive importer.

Every SYNC_INTERVAL seconds, for each event with auto-import switched on, this
lists the event's Drive folder, downloads anything it has not seen before, sends
it to the face-scanning sidecar, and files it as an event photo - so a photo that
lands in Drive shows up for guests a minute or two later without anyone opening
the organizer dashboard.

It owns its own SQLite connection: Flask's per-request `g.db` is not usable from a
background thread.
"""
import json
import os
import sqlite3
import threading
import time
import traceback
import uuid

import google_drive
import scanner_client

SYNC_INTERVAL = float(os.environ.get("SYNC_INTERVAL", "60"))
# How many new photos one pass will import per event. Keeps a 500-photo backlog from
# blocking every other event behind it; the next pass picks up where this left off.
BATCH_LIMIT = int(os.environ.get("SYNC_BATCH", "25"))

_config = {}      # filled in by configure()
_log_lock = threading.Lock()


def configure(db_path, photo_dir, allowed_ext, make_thumb=None):
    _config.update(db_path=db_path, photo_dir=photo_dir, allowed_ext=allowed_ext,
                   make_thumb=make_thumb)


def _log(msg):
    with _log_lock:
        print(f"[drive-sync] {msg}", flush=True)


def connect():
    conn = sqlite3.connect(_config["db_path"], timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


# ------------------------------------------------------------------ account
def get_account(conn):
    return conn.execute("SELECT * FROM google_account WHERE id = 1").fetchone()


def save_account(conn, email, refresh_token, access_token, expires_in):
    conn.execute(
        """INSERT INTO google_account (id, email, refresh_token, access_token, expires_at)
           VALUES (1, ?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET
             email = excluded.email,
             refresh_token = COALESCE(excluded.refresh_token, google_account.refresh_token),
             access_token = excluded.access_token,
             expires_at = excluded.expires_at""",
        (email, refresh_token, access_token, time.time() + float(expires_in or 0)),
    )
    conn.commit()


def clear_account(conn):
    row = get_account(conn)
    if row and row["refresh_token"]:
        google_drive.revoke(row["refresh_token"])
    conn.execute("DELETE FROM google_account WHERE id = 1")
    conn.execute("UPDATE events SET drive_enabled = 0")
    conn.commit()


def access_token(conn):
    """A valid access token, refreshed if it is about to expire. None if not connected."""
    row = get_account(conn)
    if row is None:
        return None
    if row["access_token"] and (row["expires_at"] or 0) > time.time() + 120:
        return row["access_token"]
    tok = google_drive.refresh(row["refresh_token"])
    conn.execute(
        "UPDATE google_account SET access_token = ?, expires_at = ? WHERE id = 1",
        (tok.get("access_token"), time.time() + float(tok.get("expires_in") or 0)),
    )
    conn.commit()
    return tok.get("access_token")


# ------------------------------------------------------------------ importing
def _note(conn, event_id, error=None):
    conn.execute(
        "UPDATE events SET drive_last_check = ?, drive_last_error = ? WHERE id = ?",
        (time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()), error, event_id),
    )
    conn.commit()


def import_event(conn, event, token):
    """Import new Drive photos for one event. Returns (imported, skipped, faces)."""
    files = google_drive.list_images(token, event["drive_folder_id"])
    known = {
        r["source_key"]
        for r in conn.execute(
            "SELECT source_key FROM photos WHERE event_id = ? AND source_key IS NOT NULL",
            (event["id"],),
        )
    }

    imported = skipped = total_faces = 0
    folder = os.path.join(_config["photo_dir"], event["slug"])
    os.makedirs(folder, exist_ok=True)

    for f in files:
        if imported >= BATCH_LIMIT:
            break
        source_key = f"drive:{f['id']}"
        if source_key in known:
            continue
        ext = google_drive.MIME_EXT.get(f.get("mimeType", ""))
        if ext is None or ext not in _config["allowed_ext"]:
            skipped += 1
            continue

        try:
            blob = google_drive.download(token, f["id"])
            faces = scanner_client.scan(blob)
        except scanner_client.ScannerUnavailable:
            raise                                  # abort the pass; retry next tick
        except google_drive.DriveError:
            raise
        except Exception as exc:                   # one bad file must not stall the folder
            _log(f"{event['slug']}: skipping {f.get('name')!r} - {exc}")
            skipped += 1
            continue

        filename = f"{uuid.uuid4().hex}{ext}"
        with open(os.path.join(folder, filename), "wb") as fh:
            fh.write(blob)
        if _config.get("make_thumb"):
            _config["make_thumb"](event["slug"], filename)
        try:
            cur = conn.execute(
                "INSERT INTO photos (event_id, filename, original_name, source_key) VALUES (?, ?, ?, ?)",
                (event["id"], filename, (f.get("name") or "")[:200], source_key),
            )
            conn.executemany(
                "INSERT INTO faces (photo_id, descriptor) VALUES (?, ?)",
                [(cur.lastrowid, json.dumps([round(x, 6) for x in d])) for d in faces],
            )
            conn.commit()
        except sqlite3.IntegrityError:
            # Another process imported the same file first; drop our copy.
            conn.rollback()
            os.remove(os.path.join(folder, filename))
            continue

        known.add(source_key)
        imported += 1
        total_faces += len(faces)
        _log(f"{event['slug']}: imported {f.get('name')!r} ({len(faces)} face(s))")

    return imported, skipped, total_faces


def sync_once(conn=None):
    """One pass over every event with auto-import on. Returns a summary dict."""
    own = conn is None
    conn = conn or connect()
    summary = {"events": 0, "imported": 0, "skipped": 0}
    try:
        events = conn.execute(
            """SELECT * FROM events
               WHERE drive_enabled = 1 AND drive_folder_id IS NOT NULL"""
        ).fetchall()
        if not events:
            return summary

        try:
            token = access_token(conn)
        except google_drive.DriveError as exc:
            for ev in events:
                _note(conn, ev["id"], f"Google sign-in problem: {exc}")
            return summary
        if token is None:
            for ev in events:
                _note(conn, ev["id"], "Google Drive is not connected")
            return summary

        for ev in events:
            summary["events"] += 1
            try:
                imported, skipped, _ = import_event(conn, ev, token)
                summary["imported"] += imported
                summary["skipped"] += skipped
                _note(conn, ev["id"], None)
            except scanner_client.ScannerUnavailable as exc:
                _note(conn, ev["id"], f"Face scanner unavailable: {exc}")
            except google_drive.DriveError as exc:
                _note(conn, ev["id"], str(exc))
            except Exception as exc:
                _log(f"{ev['slug']}: unexpected error\n{traceback.format_exc()}")
                _note(conn, ev["id"], f"Unexpected error: {exc}")
        return summary
    finally:
        if own:
            conn.close()


# ------------------------------------------------------------------ lease + loop
# Several gunicorn workers share one database. Without a lease each would poll Drive
# and download every photo, burning API quota for nothing, so exactly one process
# holds the sync job at a time and the others idle.
def _claim(conn, owner):
    now = time.time()
    stale = now - SYNC_INTERVAL * 3
    conn.execute("INSERT OR IGNORE INTO sync_lease (id, owner, heartbeat) VALUES (1, NULL, 0)")
    cur = conn.execute(
        """UPDATE sync_lease SET owner = ?, heartbeat = ?
           WHERE id = 1 AND (owner = ? OR owner IS NULL OR heartbeat < ?)""",
        (owner, now, owner, stale),
    )
    conn.commit()
    return cur.rowcount > 0


def run_forever():
    owner = f"{os.getpid()}@{uuid.uuid4().hex[:6]}"
    conn = connect()
    _log(f"worker {owner} started (every {SYNC_INTERVAL:.0f}s)")
    while True:
        try:
            if _claim(conn, owner):
                sync_once(conn)
        except Exception:
            _log(f"sync pass failed\n{traceback.format_exc()}")
        time.sleep(SYNC_INTERVAL)


def start_background():
    t = threading.Thread(target=run_forever, name="drive-sync", daemon=True)
    t.start()
    return t
