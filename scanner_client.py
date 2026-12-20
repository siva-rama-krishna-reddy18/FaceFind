"""
Talks to the face-scanning sidecar (see scanner/).

Photos that arrive from Google Drive never pass through a browser, so something
server-side has to turn them into the same 128-number face descriptors the browser
produces. The sidecar runs the identical @vladmandic/face-api models, so the
descriptors land in the same embedding space and guest selfies still match.

Verified against the browser on 6 multi-face test photos (22 faces): every selfie
still matched its own face first, mean distance 0.125 vs 0.135 for the browser
pipeline, against a 0.5 match threshold.
"""
import math
import os

import requests

SCANNER_URL = os.environ.get("SCANNER_URL", "http://127.0.0.1:5100").rstrip("/")
SCAN_TIMEOUT = float(os.environ.get("SCANNER_TIMEOUT", "180"))


class ScannerUnavailable(RuntimeError):
    """The sidecar is not running, still loading, or refused the image."""


def _valid(d):
    return (
        isinstance(d, list)
        and len(d) == 128
        and all(isinstance(x, (int, float)) and math.isfinite(x) for x in d)
    )


def status():
    """-> (ready: bool, detail: str). Never raises; used for the admin status line."""
    try:
        r = requests.get(f"{SCANNER_URL}/health", timeout=5)
        if r.status_code != 200:
            return False, f"scanner returned HTTP {r.status_code}"
        if not r.json().get("ready"):
            return False, "scanner is still loading its models"
        return True, "ready"
    except requests.RequestException:
        return False, f"no scanner reachable at {SCANNER_URL}"


def scan(image_bytes):
    """Image bytes -> list of 128-number descriptors. Raises ScannerUnavailable."""
    try:
        r = requests.post(
            f"{SCANNER_URL}/scan",
            data=image_bytes,
            headers={"Content-Type": "application/octet-stream"},
            timeout=SCAN_TIMEOUT,
        )
    except requests.RequestException as exc:
        raise ScannerUnavailable(f"could not reach the scanner at {SCANNER_URL}: {exc}") from exc

    if r.status_code != 200:
        detail = ""
        try:
            detail = r.json().get("error", "")
        except ValueError:
            pass
        raise ScannerUnavailable(f"scanner HTTP {r.status_code }{': ' + detail if detail else ''}")

    faces = r.json().get("faces", [])
    if not isinstance(faces, list) or not all(_valid(f) for f in faces):
        raise ScannerUnavailable("scanner returned malformed face data")
    return faces
