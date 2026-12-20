# FrostPlate ❄️

A quiet, minimalistic winter fogged-window messaging app built with **FastAPI**, **Neon Postgres**, **HTML5 Canvas**, **AWS Cedar (`cedarpy`)**, and **Powertools for AWS (`aws-lambda-powertools`)**.

Breathe warm mist onto a frosted winter window, write a message with your finger or mouse, optionally record a synced behind-the-glass webcam clip, add a personal note, and share a zero-login link that replays your message from either side of the pane.

- **Live App:** https://frostplate.vercel.app
- **Repository:** https://github.com/its-coder/Frost

## Features

- **5 Realistic Winter Backdrops:** *Midnight Train*, *Snow Balcony*, *Rainy Car Pane*, *Cabin Woods*, and *Snowfall Street* — served locally for clean PNG export.
- **Custom View (`+ My View`):** Upload your own photo (JPG/PNG/WebP, max 8 MB) or looping video (MP4/WebM, max 15 MB) via **Change Backdrop**.
- **Day → Sunset → Freezing Night Lighting Engine:** Real-time color grading, ambient snowfall, and condensation creeping across the glass as temperature drops.
- **Circle to Fog:** Lasso any area to breathe warm mist onto it, then immediately write inside it.
- **Simple Writing Dock:** Responsive **Write** brush (default small size `10`, with 4 size presets), **Undo**, and one-tap **Clear**.
- **Synced Behind-the-Glass Webcam Recording:** Compact clip (`480×360` ideal, `550 kbps`) timed to your stroke timestamps and served with HTTP `Range` support for smooth looping and seeking.
- **Real vs. Mirrored Invite Modes:**
  - **Real:** Recipients open on the *Other Side of the Glass* (mirrored strokes + diffused sender video) and can flip to the *Sender's View* (if allowed).
  - **Mirrored:** Locked to the sender's video with strokes shown as painted.
  - Switching between **Real** and **Mirrored** after generating a link automatically updates the link for the new mode.
- **Optional Note on Share:** Attach a short note (up to 300 characters) that appears as a frosted black-text note card below the top bar when the recipient opens the link.
- **Social Sharing:** Built-in sharing for **WhatsApp**, **Instagram** (copy + DM), **Telegram**, **X / Twitter**, **Email**, **Copy Link**, and native mobile share (`navigator.share`).
- **PNG Export:** Save a snapshot of your frosted glass memory directly to your device.
- **Optional Accounts & Frozen Memories:** No login is required to create or share notes. After sharing, a gentle optional prompt lets users sign in (salted PBKDF2-SHA256 + hashed `HttpOnly` session tokens, with a Show/Hide password toggle) to keep and revisit their links inside **Frozen Memories**.
- **Mobile-Ready Layout:** Responsive design (`100dvh`, safe-area insets, scrollable dock and modals, touch drawing via `touch-action: none`).

## Storage & Architecture

- **Production (Vercel):** Persistent **Neon Postgres** (`DATABASE_URL` / `POSTGRES_URL`) stores:
  - `plates` (shared glass state, strokes, fog polygons, optional note, mode, policy)
  - `media_blobs` (`BYTEA` storage for recorded webcam clips, custom backdrops, and overlays)
  - `users` & `sessions` (optional accounts with 30-day sessions)
  - `memories` (saved **Frozen Memories** per user)
- **Local Development:** Automatically falls back to **SQLite WAL** (`./data/frostplate.sqlite3`) and local file storage when `DATABASE_URL` is not set.
- **Policy Enforcement & Telemetry:** Server-side authorization via `cedarpy` (`policies.cedar`) with structured logging and metrics via `aws-lambda-powertools`.

## Local Run

```bash
git clone https://github.com/its-coder/Frost.git
cd Frost
pip install -r requirements.txt
uvicorn app:app --reload --port 8000
```

Open `http://localhost:8000` in Chrome, Edge, or Safari.

To connect Postgres locally, set:

```bash
DATABASE_URL=postgresql://...
```

## Deployment

- **Vercel:** Deployed directly from `app.py` (FastAPI) with Neon Postgres provisioned via Vercel Marketplace.
- **Docker / Render / Railway / Fly.io:** Also includes `Dockerfile`, `Procfile`, and `render.yaml` (`PORT` is honored automatically, `--proxy-headers` enabled).
- **Health Check:** `GET /health` → `{"status": "ok", "engine": "aws-cedar-powertools", "database": "postgres"}`
