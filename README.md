# FrostPlate ❄️

A quiet, minimalistic winter fogged-window messaging app built with **FastAPI**, **AWS Cedar (`cedarpy`)**, and **Powertools for AWS (`aws-lambda-powertools`)**.

Write a message on a frosted winter window, sync a live diffused webcam clip behind the glass, optionally upload your own view or window frame overlay, and share an unguessable zero-login invite link protected live by AWS Cedar policies.

## Features

- **5 Realistic Winter Backdrops** (*Midnight Train*, *Silent Snow Balcony*, *Rainy Car Pane*, *Quiet Cabin Woods*, *Snowfall Street*) served locally for zero CORS tainting during PNG/postcard export
- **Custom View ("My View")**: Upload your own photo (JPG/PNG/WebP, max 8 MB) or looping video (MP4/WebM, max 15 MB) as the window backdrop
- **Custom Window Overlay ("My Window")**: Choose from *Minimal Frameless*, *Classic Wood Pane*, or *Arch Window*, or upload your own window photo/PNG with adjustable **Opacity** and **Blend Mode** (`Normal`, `Multiply`, `Screen`)
- **Sun → Sunset → Freezing Night Lighting Engine**: Real-time color grading + cold edge condensation creeping across the glass as temperature drops
- **Circle to Fog**: Lasso any area to breathe warm mist onto it, then immediately write inside it
- **Behind-the-Glass Webcam Recording**: Synced to your stroke timestamps
- **Real / Mirrored Invite Modes**:
  - **Real**: Recipients open on the *Other Side of the Glass* (mirrored strokes + diffused sender video) and can **Flip Glass** to the un-mirrored *Sender's View*
  - **Mirrored**: Locked to the sender's video only with strokes shown as painted (no side switching)
- **Live AWS Cedar Authorization + Powertools for AWS Telemetry**: Structured JSON logs + CloudWatch EMF metrics streamed to stdout and visible inside the toggleable Cedar shield drawer
- **Concurrent Multi-User Storage**: SQLite in WAL mode (`PRAGMA journal_mode=WAL;`), streaming chunked uploads, strict MIME/size checks, and automatic expiration cleanup

## Local Run

```bash
pip install -r requirements.txt
uvicorn app:app --reload --port 8000
```

Open `http://localhost:8000` in Chrome or Edge.

## One-Click Deployment (HTTPS required for cross-device webcam)

- **Render**: Push this folder to GitHub and deploy with the included `render.yaml` + `Dockerfile`.
- **Railway / Fly.io**: Deploy directly from the `Dockerfile` (`PORT` is automatically honored, `--proxy-headers` enabled).
- **Health Check**: `GET /health` → `{"status": "ok", "engine": "aws-cedar-powertools"}`
- **Persistent Data**: Configure `DATA_DIR` env var (defaults to `./data`).
