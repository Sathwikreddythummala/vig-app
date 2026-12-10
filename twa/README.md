# Vigneshwara Fleet — Driver Android App (Play Store)

This turns the **existing driver PWA** (`/driver-portal`) into a real, installable
**Android app** using a **TWA (Trusted Web Activity)**. The app is a thin native shell
that opens the live driver portal full-screen, with **no browser address bar**. Every
feature you already have — PIN login, camera scan + retake, salary/expense/trip views —
works as-is, and the app **auto-updates whenever you deploy vig-app** (no new Play
release needed for web changes).

> You only publish a new Play release when you change the *shell* (icon, name, package,
> Android target-SDK bumps), not for normal site updates.

---

## 0. One-time decisions (already set)

| Item | Value | Where to change |
|---|---|---|
| Package id | `com.vigneshwara.fleetdriver` | `twa-manifest.json` **and** `TWA_PACKAGE_NAME` env + `main.py` |
| Host (domain) | `vig-app.onrender.com` | `twa-manifest.json` (`host`, `*Url`, `fullScopeUrl`) |
| Start URL | `/driver-portal` | `twa-manifest.json` |
| App name | Vigneshwara Fleet - Driver | `twa-manifest.json` |

⚠️ **If the drivers use a custom domain** (not `vig-app.onrender.com`), change the host
in `twa-manifest.json` (every URL) **and** make sure `/.well-known/assetlinks.json` is
served from that same domain. The domain is baked into the app and must match exactly.

---

## 1. Prerequisites (install once)

- **Node.js** — already installed (v24).
- **Bubblewrap CLI** — already installed. (If not: `npm i -g @bubblewrap/cli`.)
- **JDK 17** and the **Android SDK** — Bubblewrap can download and manage these for you.
  On first `init` it offers to install them; accept. Or run:
  ```
  bubblewrap doctor
  ```
  and follow what it reports. (JDK is **not** currently on this machine.)

---

## 2. Build the app bundle

From this `twa/` folder:

```
cd twa
bubblewrap init --manifest https://vig-app.onrender.com/static/driver.webmanifest
```

When prompted, use the values from `twa-manifest.json` in this folder:
- Application name: **Vigneshwara Fleet - Driver**, launcher: **Fleet Driver**
- Package id: **com.vigneshwara.fleetdriver**
- Display mode: **standalone**, Orientation: **portrait**
- Status bar color: **#FFD54F**
- Start URL: **/driver-portal**
- **Signing key:** choose **create a new one** → it generates `android.keystore`.
  👉 **Back up `android.keystore` and the passwords somewhere safe. If you lose them you
  can never update the app on Play.** (This folder's `.gitignore` keeps the keystore out
  of git — never commit it.)

Then build:

```
bubblewrap build
```

Output:
- **`app-release-bundle.aab`** → this is what you upload to Play Store.
- **`app-release-signed.apk`** → for testing on a phone.

Test on a connected phone / emulator:
```
bubblewrap install
```

---

## 3. Connect the app to the website (Digital Asset Links)

This is what removes the address bar. The site must publish the **SHA-256 fingerprint of
the key that signs the installed app**. vig-app already serves this at
`https://vig-app.onrender.com/.well-known/assetlinks.json`.

**Recommended: use Google Play App Signing** (Play re-signs your app):
1. Upload the AAB to Play Console (step 4). Play App Signing is on by default.
2. Go to **Play Console → Test and release → Setup → App signing**.
3. Copy the **"App signing key certificate" SHA-256 fingerprint**, and also the
   **"Upload key certificate" SHA-256**.
4. On **Render → vig-app → Environment**, set:
   ```
   TWA_SHA256_FINGERPRINTS = <app-signing-SHA256>,<upload-key-SHA256>
   ```
   (comma-separated, colon-format like `AB:CD:...`). Redeploy.
5. Verify in a browser: open
   `https://vig-app.onrender.com/.well-known/assetlinks.json`
   and confirm your fingerprint(s) appear.

> `main.py` also has a committed default fingerprint from earlier setup. If it is **not**
> your real signing key, it's harmless (ignored by Android) — but your real one **must**
> be present via the env var above, or the app will show a URL bar.

To read a **local** keystore's fingerprint instead of Play's:
```
keytool -list -v -keystore android.keystore -alias driver
```
Copy the `SHA256:` line.

---

## 4. Publish on Google Play

1. **Create a Play Console developer account** — one-time **$25** fee (you do this with
   your own Google account; I can't create or pay for it).
2. **Create app** → app name "Vigneshwara Fleet - Driver", type: App, Free.
3. **Internal testing track first:** upload `app-release-bundle.aab`, add driver emails as
   testers, install via the opt-in link on their phones, and confirm:
   - the app opens full-screen with **no address bar** (means asset links verified),
   - PIN login works, and the **camera scan prompts for camera permission** and works.
4. Fill the required listing items:
   - Short + full description, app **icon (512×512)**, **feature graphic (1024×500)**,
     at least 2 phone **screenshots**.
   - **Privacy policy URL** (required — the app handles driver data). A simple hosted
     page is enough.
   - **Data safety** form: declare that the app collects driver-entered data (name/PIN,
     photos, odometer/trip data) and uses the **camera**.
   - Content rating questionnaire.
5. Promote from internal testing → **Production** when happy.

---

## 5. Camera & permissions

No code change needed. A TWA renders through Chrome, so the existing `getUserMedia`
camera scan works. Android asks the driver for **camera permission** the first time they
tap "Open Camera". (The web manifest/site already drive this.)

---

## 6. Updating later

- **Website/feature changes** (what we normally do in vig-app): just deploy — the app
  shows the new version automatically. **No Play release needed.**
- **Shell changes** (icon, app name, package, yearly target-SDK bump): bump
  `appVersionCode` (and `appVersionName`) in `twa-manifest.json`, run
  `bubblewrap update && bubblewrap build`, upload the new AAB to Play.

---

## Files in this folder

- `twa-manifest.json` — Bubblewrap configuration (edit host/colors/version here).
- `.gitignore` — keeps the keystore, build outputs, and generated Android project out of git.
- `README.md` — this guide.

The generated Android project, `android.keystore`, and `.aab`/`.apk` files are **not**
committed (see `.gitignore`). Keep the keystore backed up privately.
