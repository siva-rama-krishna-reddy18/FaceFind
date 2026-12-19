# FaceFind – find your event photos with a selfie

1. **You (organizer)** create an event and upload the photos.
2. The site shows a **QR code** for that event. Print it or put it on a screen.
3. **Guests** scan it, take a selfie, and see only the photos they appear in. They can save them to their phone.

## How it works

- Face recognition runs **in the browser** with [face-api.js](https://github.com/vladmandic/face-api), so the server needs no AI libraries or GPU.
- When you upload a photo, your browser finds every face in it and turns each one into a "face code", a list of 128 numbers. The photo and its face codes are saved on the server.
- When a guest takes a selfie, their phone works out the face code for it and sends **only that code** to the server. The selfie itself is never uploaded or stored.
- The server compares the guest's code with every face code in the event and returns the photos that are close enough.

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

## Put it online

Any host that runs Python works: Render, Railway, Fly.io, PythonAnywhere, or your own VPS.

- Start command: `gunicorn -w 2 -b 0.0.0.0:$PORT app:app`
- Environment variables:
  - `ADMIN_PASSWORD` – **required**, your organizer password
  - `DATA_DIR` – where photos and the database are saved (point it at a **persistent disk**,
    otherwise photos vanish when the server restarts)
  - `MATCH_THRESHOLD` – optional, default `0.5`. Lower = stricter (fewer wrong photos, might miss some).
    Higher, like `0.55`, finds more but may show other people's photos.

The QR code uses the address you are viewing the organizer page from, so open the organizer page on your real domain before downloading the QR code.

## Files

| File | What it does |
|---|---|
| `app.py` | The server: events, photo storage, face matching |
| `static/admin.html` | Organizer page: log in, create events, upload photos, get the QR code |
| `static/guest.html` | Guest page: consent, selfie, results gallery |
| `static/face.js` | Shared face detection code |
| `static/style.css` | Styling |

## Tips for good results

- Uploading is slower than normal because each photo is scanned for faces. Use a laptop, not a phone, for big batches. Expect around 1–3 seconds per photo.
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
