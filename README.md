# FaceFind – find your event photos with a selfie

1. **You (organizer)** create an event and upload the photos.
2. The site shows a **QR code** for that event. Print it or put it on a screen.
3. **Guests** scan it, take a selfie, and see only the photos they appear in. They can save them to their phone.

## How it works

- Face recognition runs **in the browser** with [face-api.js](https://github.com/vladmandic/face-api), so the server needs no AI libraries or GPU.
- Photos that arrive from **Google Drive** never pass through a browser, so those are scanned by a small
  companion process (`scanner/`) that runs the *same* face-api.js models. Both routes therefore produce
  face codes that mean the same thing, and a guest's selfie matches either way.
- When you upload a photo, your browser finds every face in it and turns each one into a "face code", a list of 128 numbers. The photo and its face codes are saved on the server.
- When a guest takes a selfie, their phone works out the face code for it and sends **only that code** to the server. The selfie itself is never uploaded or stored.
- The server compares the guest's code with every face code in the event and returns the photos that are close enough.
- Result grids load small cached copies of each photo (400px) rather than the originals, so matches appear
  almost immediately. Tapping a photo, or saving it, still gives the full-size original.

## Run it on your computer

You need Python 3.9 or newer.

```bash
cd facefind
pip install -r requirements.txt

# Mac / Linux
ADMIN_PASSWORD=your-secret python app.py

# Windows (PowerShell)
$env:ADMIN_PASSWORD="your-secret"; python app.py
```

Open **http://localhost:5000**, log in with your password, create an event, and upload photos.

> Phone cameras only work on **HTTPS** sites (or `localhost`). To try it from your phone before going live,
> run `ngrok http 5000` (free at ngrok.com) and open the https link it gives you. Create the event
> from that link too, so the QR code points to the public address.

## Shooting live: auto-upload from your camera folder

If your camera is tethered to the laptop (by USB/Wi-Fi with EOS Utility, Nikon NX Tether, Lightroom tethering, Capture One, digiCamControl, etc.), every shot lands in one folder. FaceFind can upload them as they arrive:

1. Open the organizer page in **Google Chrome or Microsoft Edge** on that laptop and open your event.
2. Click **Choose folder & start watching** and pick the camera's output folder. Chrome will ask once for permission.
3. Leave the tab open. The page checks the folder every 4 seconds, waits for each photo to finish saving, scans it for faces and uploads it. Guests can find new photos within seconds.

Notes:
- Set your camera or tether app to save **JPEG** (or RAW + JPEG). Browsers can't read RAW files (.CR2, .CR3, .NEF, .ARW), so those are skipped.
- Subfolders (up to 3 levels deep) are included, which suits apps that make one folder per day.
- Photos are never uploaded twice, even if you stop and restart watching or reload the page.
- Keep the laptop plugged in. The page asks the screen to stay awake, but turn off sleep in your power settings to be safe.
- The laptop needs internet if the site is hosted online. If the connection drops, failed photos are retried automatically.
- Firefox and Safari can't watch a folder, but they can upload a whole folder in one go.

## Automatic import from Google Drive

Instead of watching a folder on a laptop, you can point each event at a Google Drive folder. FaceFind
checks it on its own, so a camera that uploads straight to Drive (or anyone dropping photos in from their
phone) needs nobody sitting at a computer.

This needs two things running: the **face scanner** and your own **Google credentials**.

### 1. Start the face scanner

The scanner is a small Node process that turns photos into face codes on the server. It needs Node 18+.

```bash
cd scanner
npm install
npm start          # first run downloads ~12 MB of face models, then listens on 127.0.0.1:5100
```

Leave it running alongside `app.py`. FaceFind works fine without it - you just won't be able to import
from Drive, and the dashboard will say so.

### 2. Create your Google credentials

Only you can do this, because the folders belong to your Google account:

1. Go to [console.cloud.google.com](https://console.cloud.google.com) and create a project.
2. **APIs & Services -> Library** -> search "Google Drive API" -> **Enable**.
3. **APIs & Services -> OAuth consent screen** -> choose **External**. Under **Test users**, add the
   Google account whose Drive holds the photos. (Google calls Drive access a "sensitive" scope, so an
   unverified app only works for the test users you list - which is all you need for your own copy.)
4. **Credentials -> Create credentials -> OAuth client ID -> Web application**. Under
   **Authorized redirect URIs** add exactly:
   `http://localhost:5000/api/admin/google/callback`
   If FaceFind is hosted somewhere, use that address instead, e.g.
   `https://photos.example.com/api/admin/google/callback`
5. Copy the client ID and client secret into the environment before starting FaceFind:

```bash
# Mac / Linux
export GOOGLE_CLIENT_ID=...apps.googleusercontent.com
export GOOGLE_CLIENT_SECRET=...
export GOOGLE_REDIRECT_URI=http://localhost:5000/api/admin/google/callback   # only if not the default
ADMIN_PASSWORD=your-secret python app.py

# Windows (PowerShell)
$env:GOOGLE_CLIENT_ID="...apps.googleusercontent.com"
$env:GOOGLE_CLIENT_SECRET="..."
$env:ADMIN_PASSWORD="your-secret"; python app.py
```

**Never commit these values.** They belong in environment variables or your host's secret store.

### 3. Connect and pick a folder

1. Open your event in the organizer page.
2. Under **Automatic import from Google Drive**, click **Connect Google Drive** and sign in. You only do
   this once, not per event.
3. In Google Drive, open the folder, copy the link from the address bar, and paste it into
   **Drive folder for this event**. Click **Use this folder**.

From then on FaceFind checks that folder every minute, imports anything new, scans it, and makes it
findable. **Check for new photos now** does it immediately if you don't want to wait.

### On the day

1. Connect the camera to Wi-Fi (or a phone hotspot) so its own app uploads to Drive.
2. Create the event in FaceFind and paste the Drive folder link.
3. Shoot. Each photo shows up for guests a minute or two later.

Notes:
- Only JPEG, PNG and WebP are imported. RAW files and videos in the folder are skipped.
- The same Drive file is never imported twice, even across restarts.
- If the scanner stops, nothing is lost: photos stay in Drive and import on the next check.
- Deleting a photo in Drive does **not** remove it from FaceFind; delete it from the photo library.
- Disconnecting revokes FaceFind's access at Google and stops auto-import for every event.

## Put it online

Any host that runs Python works: Render, Railway, Fly.io, PythonAnywhere, or your own VPS.

- Start command: `gunicorn -w 2 -b 0.0.0.0:$PORT app:app`
- Environment variables:
  - `ADMIN_PASSWORD` – **required**, your organizer password
  - `DATA_DIR` – where photos and the database are saved (point it at a **persistent disk**,
    otherwise photos vanish when the server restarts)
  - `MATCH_THRESHOLD` – optional, default `0.5`. Lower = stricter (fewer wrong photos, might miss some).
    Higher, like `0.55`, finds more but may show other people's photos.
  - `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` – optional, only for Drive import (see above)
  - `GOOGLE_REDIRECT_URI` – must match your real address, e.g.
    `https://photos.example.com/api/admin/google/callback`
  - `THUMB_MAX` – optional, default `400`, long edge in pixels of the grid thumbnails
  - `SCANNER_URL` – optional, default `http://127.0.0.1:5100`, where the face scanner is listening
  - `SYNC_INTERVAL` – optional, default `60` seconds between Drive checks
  - `SYNC_ENABLED` – optional, set to `0` on a process that should serve pages but never poll Drive

Run the scanner as a second process on the same host (`cd scanner && npm start`), or set `SCANNER_URL`
to wherever it lives. Several gunicorn workers are fine: they agree among themselves so that only one
polls Drive at a time.

Because the database now holds a Google **refresh token**, treat `DATA_DIR` as a secret: anyone who can
read `facefind.db` can read that Drive account until you disconnect.

The QR code uses the address you are viewing the organizer page from, so open the organizer page on your real domain before downloading the QR code.

## Files

| File | What it does |
|---|---|
| `app.py` | The server: events, photo storage, face matching |
| `static/admin.html` | Organizer page: log in, create events, upload photos, get the QR code |
| `static/guest.html` | Guest page: consent, selfie, results gallery |
| `static/face.js` | Shared face detection code |
| `static/style.css` | Styling |
| `scanner/server.js` | Face scanner: same face-api.js models, run on the server for Drive photos |
| `scanner_client.py` | Talks to the scanner |
| `google_drive.py` | Google sign-in and the Drive calls FaceFind needs |
| `drive_sync.py` | Background worker that imports new Drive photos |

## Tips for good results

- Uploading is slower than normal because each photo is scanned for faces. Use a laptop, not a phone, for big batches. Expect around 1–3 seconds per photo.
- A guest's first visit downloads about 12 MB of face models. It happens while they read the page and tick
  the consent box, so it is usually finished before they tap, and the progress panel says so when it isn't.
- Reading a guest's face takes a second or two on the phone itself. That is the model running, and it does
  not get faster with a smaller photo.
- Faces that are very small, blurry, side-on or covered (sunglasses, masks) may not be found.
- Ask guests for a front-facing selfie in good light.

## Privacy and legal (please read)

Face data counts as **biometric data** in many places, including under the EU/UK GDPR, India's DPDP Act and Illinois BIPA in the US.
Before you use this for real events:

- Tell guests that event photos will be face-scanned (a sign beside the QR code works well) and
  let people opt out. You can delete any photo from the organizer page.
- The guest page already asks for consent and doesn't store selfies. Keep it that way.
- **Anyone with the QR link could upload someone else's picture** and see that person's photos.
  For private events, only share the QR code at the venue. Possible upgrades: an event PIN, or a link that stops working after a set date.
- Delete events once guests have had time to download their photos.
- Change the default password and use HTTPS.

## Ideas for next steps

- Event PIN or expiry date
- Create small thumbnails so the gallery loads faster
- A "Download all my photos" zip button
- Photographer branding and a watermark
- Upload straight from the server folder for very large events (needs server-side face detection)
