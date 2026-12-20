"""
Thin Google Drive client: OAuth 2.0 authorization-code flow plus the three Drive
calls FaceFind needs (list a folder, read a file, identify the account).

Deliberately built on `requests` alone rather than the google-api-python-client
stack - FaceFind only ever touches four endpoints, and this keeps the install to
one dependency the project already needs.

Setup is the organizer's job, because only they can create credentials for their
own Google account:

  1. console.cloud.google.com -> create a project
  2. APIs & Services -> Library -> enable "Google Drive API"
  3. APIs & Services -> OAuth consent screen -> External; add your own Google
     account under "Test users"
  4. Credentials -> Create credentials -> OAuth client ID -> Web application.
     Authorized redirect URI must exactly equal GOOGLE_REDIRECT_URI below.
  5. Export GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET before starting FaceFind.

Never commit these values: this repository is public.
"""
import os
import re

import requests

CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "")
CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "")
REDIRECT_URI = os.environ.get(
    "GOOGLE_REDIRECT_URI", "http://localhost:5000/api/admin/google/callback"
)

AUTH_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
REVOKE_ENDPOINT = "https://oauth2.googleapis.com/revoke"
FILES_ENDPOINT = "https://www.googleapis.com/drive/v3/files"
USERINFO_ENDPOINT = "https://openidconnect.googleapis.com/v1/userinfo"

# drive.readonly is the narrowest scope that can read a folder the organizer pastes
# a link to. (drive.file would only reach files this app itself created.) Google
# treats it as "sensitive", so an unverified app is limited to its listed test
# users - which is fine for one organizer running their own copy.
SCOPES = "https://www.googleapis.com/auth/drive.readonly openid email"

MIME_EXT = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}


class DriveError(RuntimeError):
    pass


def configured():
    return bool(CLIENT_ID and CLIENT_SECRET)


def folder_id_from(text):
    """Accept a Drive folder URL in any of its usual shapes, or a bare folder id."""
    text = (text or "").strip()
    if not text:
        return None
    for pattern in (r"/folders/([A-Za-z0-9_-]{10,})", r"[?&]id=([A-Za-z0-9_-]{10,})"):
        m = re.search(pattern, text)
        if m:
            return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9_-]{10,}", text):
        return text
    return None


def auth_url(state):
    if not configured():
        raise DriveError("Google credentials are not configured on the server")
    from urllib.parse import urlencode

    return AUTH_ENDPOINT + "?" + urlencode({
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": SCOPES,
        "access_type": "offline",   # we need a refresh token to poll later
        "prompt": "consent",        # force a refresh token even on re-connect
        "include_granted_scopes": "true",
        "state": state,
    })


def _token_request(payload):
    try:
        r = requests.post(TOKEN_ENDPOINT, data=payload, timeout=30)
    except requests.RequestException as exc:
        raise DriveError(f"could not reach Google: {exc}") from exc
    if r.status_code != 200:
        detail = ""
        try:
            body = r.json()
            detail = body.get("error_description") or body.get("error", "")
        except ValueError:
            detail = r.text[:200]
        raise DriveError(f"Google rejected the request: {detail or r.status_code}")
    return r.json()


def exchange_code(code):
    return _token_request({
        "code": code,
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "redirect_uri": REDIRECT_URI,
        "grant_type": "authorization_code",
    })


def refresh(refresh_token):
    return _token_request({
        "refresh_token": refresh_token,
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "grant_type": "refresh_token",
    })


def revoke(token):
    try:
        requests.post(REVOKE_ENDPOINT, data={"token": token}, timeout=15)
    except requests.RequestException:
        pass  # local disconnect still proceeds


def account_email(access_token):
    try:
        r = requests.get(
            USERINFO_ENDPOINT, headers={"Authorization": f"Bearer {access_token}"}, timeout=20
        )
        if r.status_code == 200:
            return r.json().get("email")
    except requests.RequestException:
        pass
    return None


def _drive_get(access_token, url, **kwargs):
    try:
        r = requests.get(url, headers={"Authorization": f"Bearer {access_token}"}, timeout=60, **kwargs)
    except requests.RequestException as exc:
        raise DriveError(f"could not reach Google Drive: {exc}") from exc
    if r.status_code == 401:
        raise DriveError("Google access expired")
    if r.status_code == 403:
        raise DriveError("Google Drive refused the request (quota or permission)")
    if r.status_code == 404:
        raise DriveError("that Drive folder was not found, or this account cannot see it")
    if r.status_code != 200:
        raise DriveError(f"Google Drive returned HTTP {r.status_code}")
    return r


def folder_name(access_token, folder_id):
    r = _drive_get(
        access_token, f"{FILES_ENDPOINT}/{folder_id}",
        params={"fields": "id,name,mimeType", "supportsAllDrives": "true"},
    )
    body = r.json()
    if body.get("mimeType") != "application/vnd.google-apps.folder":
        raise DriveError("that link points at a file, not a folder")
    return body.get("name") or "Drive folder"


def list_images(access_token, folder_id):
    """Every image in the folder, oldest first, so photos import in the order they were shot."""
    out, page = [], None
    while True:
        params = {
            "q": f"'{folder_id}' in parents and trashed = false and mimeType contains 'image/'",
            "fields": "nextPageToken, files(id, name, mimeType, size, createdTime, modifiedTime)",
            "orderBy": "createdTime",
            "pageSize": "200",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        if page:
            params["pageToken"] = page
        body = _drive_get(access_token, FILES_ENDPOINT, params=params).json()
        out.extend(body.get("files", []))
        page = body.get("nextPageToken")
        if not page:
            break
    return out


def download(access_token, file_id):
    return _drive_get(
        access_token, f"{FILES_ENDPOINT}/{file_id}",
        params={"alt": "media", "supportsAllDrives": "true"},
    ).content
