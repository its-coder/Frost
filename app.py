import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlparse

import httpx
from aws_lambda_powertools import Logger, Metrics
from aws_lambda_powertools.metrics import MetricUnit
from cedarpy import Decision, is_authorized
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

# ---------------------------------------------------------------------------
# Paths & Environment Configuration
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).parent
_DEFAULT_DATA_DIR = "/tmp/frostplate-data" if os.environ.get("VERCEL") else str(BASE_DIR / "data")
DATA_DIR = Path(os.environ.get("DATA_DIR", _DEFAULT_DATA_DIR))
UPLOADS_DIR = DATA_DIR / "uploads"
CACHE_DIR = DATA_DIR / "cache"
DB_PATH = DATA_DIR / "frostplate.sqlite3"
STATIC_DIR = BASE_DIR / "static"

for d in (DATA_DIR, UPLOADS_DIR, CACHE_DIR):
    d.mkdir(parents=True, exist_ok=True)

CEDAR_POLICIES = (BASE_DIR / "policies.cedar").read_text(encoding="utf-8")

# Upload limits & strict MIME allowlists
MAX_VIDEO_BYTES = 20 * 1024 * 1024       # 20 MB webcam clip
MAX_BACKDROP_VIDEO_BYTES = 15 * 1024 * 1024  # 15 MB custom backdrop video
MAX_IMAGE_BYTES = 8 * 1024 * 1024        # 8 MB image (backdrop / window overlay)

ALLOWED_VIDEO_MIMES = {
    "video/webm": ".webm",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
}
ALLOWED_IMAGE_MIMES = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}

PROXY_ALLOWED_HOSTS = {
    "images.unsplash.com",
    "images.pexels.com",
    "videos.pexels.com",
    "cdn.pixabay.com",
}

# Official AWS Open-Source Powertools telemetry
logger = Logger(service="frostplate")
metrics = Metrics(namespace="FrostPlateWinter", service="frostplate")

# ---------------------------------------------------------------------------
# Dual-Mode Database Storage: Neon Postgres (prod) / SQLite WAL (local dev)
# ---------------------------------------------------------------------------
DATABASE_URL = (os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL") or "").strip()
USE_POSTGRES = DATABASE_URL.startswith("postgres://") or DATABASE_URL.startswith("postgresql://")

if USE_POSTGRES:
    import psycopg2
    import psycopg2.extras

_db_lock = threading.Lock()
_db_initialized = False
_last_cleanup_ts = 0.0
CLEANUP_INTERVAL_SEC = 300

SESSION_COOKIE = "frostplate_session"
SESSION_TTL_SEC = 30 * 24 * 3600  # 30 days
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _pg_connect():
    return psycopg2.connect(DATABASE_URL, connect_timeout=15)


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=30000;")
    return conn


def init_db() -> None:
    global _db_initialized
    if _db_initialized:
        return
    with _db_lock:
        if _db_initialized:
            return
        if USE_POSTGRES:
            conn = _pg_connect()
            try:
                cur = conn.cursor()
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS plates (
                        plate_id TEXT PRIMARY KEY,
                        data_json TEXT NOT NULL,
                        created_at BIGINT NOT NULL,
                        expires_at BIGINT NOT NULL
                    )
                    """
                )
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS idx_plates_expires_at ON plates(expires_at)"
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS users (
                        id TEXT PRIMARY KEY,
                        email TEXT UNIQUE NOT NULL,
                        display_name TEXT NOT NULL,
                        password_salt TEXT NOT NULL,
                        password_hash TEXT NOT NULL,
                        created_at BIGINT NOT NULL
                    )
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS sessions (
                        token_hash TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        created_at BIGINT NOT NULL,
                        expires_at BIGINT NOT NULL
                    )
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS memories (
                        id TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        plate_id TEXT NOT NULL,
                        title TEXT NOT NULL,
                        backdrop TEXT,
                        view_mode TEXT,
                        has_video INTEGER DEFAULT 0,
                        temp_c INTEGER DEFAULT -4,
                        share_url TEXT,
                        created_at BIGINT NOT NULL,
                        UNIQUE(user_id, plate_id)
                    )
                    """
                )
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS idx_memories_user_created ON memories(user_id, created_at DESC)"
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS media_blobs (
                        plate_id TEXT NOT NULL,
                        kind TEXT NOT NULL,
                        mime_type TEXT NOT NULL,
                        data BYTEA NOT NULL,
                        size_bytes BIGINT NOT NULL,
                        created_at BIGINT NOT NULL,
                        PRIMARY KEY (plate_id, kind)
                    )
                    """
                )
                conn.commit()
                cur.close()
                _db_initialized = True
            finally:
                conn.close()
        else:
            conn = get_db()
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS plates (
                        plate_id TEXT PRIMARY KEY,
                        data_json TEXT NOT NULL,
                        created_at INTEGER NOT NULL,
                        expires_at INTEGER NOT NULL
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_plates_expires_at ON plates(expires_at)"
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS users (
                        id TEXT PRIMARY KEY,
                        email TEXT UNIQUE NOT NULL,
                        display_name TEXT NOT NULL,
                        password_salt TEXT NOT NULL,
                        password_hash TEXT NOT NULL,
                        created_at INTEGER NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS sessions (
                        token_hash TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        created_at INTEGER NOT NULL,
                        expires_at INTEGER NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS memories (
                        id TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        plate_id TEXT NOT NULL,
                        title TEXT NOT NULL,
                        backdrop TEXT,
                        view_mode TEXT,
                        has_video INTEGER DEFAULT 0,
                        temp_c INTEGER DEFAULT -4,
                        share_url TEXT,
                        created_at INTEGER NOT NULL,
                        UNIQUE(user_id, plate_id)
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_memories_user_created ON memories(user_id, created_at DESC)"
                )
                conn.commit()
                _db_initialized = True
            finally:
                conn.close()


def _db_query_one(sql: str, params: tuple = ()) -> Optional[Dict[str, Any]]:
    init_db()
    if USE_POSTGRES:
        conn = _pg_connect()
        try:
            cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            cur.execute(sql.replace("?", "%s"), params)
            row = cur.fetchone()
            cur.close()
            return dict(row) if row else None
        finally:
            conn.close()
    with _db_lock:
        conn = get_db()
        try:
            row = conn.execute(sql, params).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()


def _db_query_all(sql: str, params: tuple = ()) -> list:
    init_db()
    if USE_POSTGRES:
        conn = _pg_connect()
        try:
            cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            cur.execute(sql.replace("?", "%s"), params)
            rows = cur.fetchall()
            cur.close()
            return [dict(r) for r in rows]
        finally:
            conn.close()
    with _db_lock:
        conn = get_db()
        try:
            rows = conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


def _db_exec(sql: str, params: tuple = ()) -> int:
    init_db()
    if USE_POSTGRES:
        conn = _pg_connect()
        try:
            cur = conn.cursor()
            cur.execute(sql.replace("?", "%s"), params)
            rc = cur.rowcount
            conn.commit()
            cur.close()
            return rc
        finally:
            conn.close()
    with _db_lock:
        conn = get_db()
        try:
            cur = conn.execute(sql, params)
            conn.commit()
            return cur.rowcount
        finally:
            conn.close()


def _save_media_blob(plate_id: str, kind: str, mime: str, data: bytes) -> int:
    init_db()
    now_int = int(time.time())
    if USE_POSTGRES:
        conn = _pg_connect()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO media_blobs (plate_id, kind, mime_type, data, size_bytes, created_at)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (plate_id, kind) DO UPDATE SET
                    mime_type = EXCLUDED.mime_type,
                    data = EXCLUDED.data,
                    size_bytes = EXCLUDED.size_bytes,
                    created_at = EXCLUDED.created_at
                """,
                (plate_id, kind, mime, psycopg2.Binary(data), len(data), now_int),
            )
            conn.commit()
            cur.close()
        finally:
            conn.close()
    return len(data)


def _load_media_blob(plate_id: str, kind: str) -> Optional[Dict[str, Any]]:
    if not USE_POSTGRES:
        return None
    init_db()
    conn = _pg_connect()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute(
            "SELECT mime_type, data, size_bytes FROM media_blobs WHERE plate_id = %s AND kind = %s",
            (plate_id, kind),
        )
        row = cur.fetchone()
        cur.close()
        if not row:
            return None
        return {
            "mime_type": row["mime_type"],
            "data": bytes(row["data"]),
            "size_bytes": row["size_bytes"],
        }
    finally:
        conn.close()


async def _read_upload_bytes(request: Request, max_bytes: int) -> bytes:
    chunks = []
    total = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"Upload exceeds limit of {max_bytes // (1024 * 1024)} MB.",
            )
        chunks.append(chunk)
    if total == 0:
        raise HTTPException(status_code=400, detail="Empty upload body.")
    return b"".join(chunks)


def _build_media_response(data: bytes, media_type: str, request: Request) -> Response:
    total = len(data)
    range_header = request.headers.get("range")
    base_headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "public, max-age=3600",
    }
    if range_header and range_header.startswith("bytes="):
        try:
            spec = range_header.replace("bytes=", "").split(",")[0].strip()
            start_s, end_s = spec.split("-", 1)
            start = int(start_s) if start_s else 0
            end = int(end_s) if end_s else total - 1
            start = max(0, min(start, total - 1))
            end = max(start, min(end, total - 1))
            chunk = data[start : end + 1]
            return Response(
                content=chunk,
                status_code=206,
                media_type=media_type,
                headers={
                    **base_headers,
                    "Content-Range": f"bytes {start}-{end}/{total}",
                    "Content-Length": str(len(chunk)),
                },
            )
        except Exception:
            pass
    return Response(
        content=data,
        media_type=media_type,
        headers={**base_headers, "Content-Length": str(total)},
    )


if not USE_POSTGRES:
    init_db()


def _hash_password(password: str, salt_hex: str) -> str:
    return hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        bytes.fromhex(salt_hex),
        120_000,
    ).hex()


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _extract_session_token(request: Request) -> Optional[str]:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        tok = auth[7:].strip()
        if tok:
            return tok
    return request.cookies.get(SESSION_COOKIE)


def get_optional_user(request: Request) -> Optional[Dict[str, Any]]:
    token = _extract_session_token(request)
    if not token:
        return None
    token_hash = _hash_token(token)
    now_int = int(time.time())
    row = _db_query_one(
        """
        SELECT u.id, u.email, u.display_name, u.created_at, s.expires_at
        FROM sessions s
        JOIN users u ON u.id = s.user_id
        WHERE s.token_hash = ?
        """,
        (token_hash,),
    )
    if not row or row["expires_at"] < now_int:
        return None
    return {
        "id": row["id"],
        "email": row["email"],
        "displayName": row["display_name"],
        "createdAt": row["created_at"],
    }


def require_user(request: Request) -> Dict[str, Any]:
    user = get_optional_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Please sign in to access Frozen Memories.")
    return user


def _create_session(user_id: str) -> str:
    token = secrets.token_urlsafe(32)
    token_hash = _hash_token(token)
    now_int = int(time.time())
    _db_exec(
        "INSERT INTO sessions (token_hash, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
        (token_hash, user_id, now_int, now_int + SESSION_TTL_SEC),
    )
    return token


def _set_session_cookie(response: Response, token: str, request: Request) -> None:
    is_https = (
        request.url.scheme == "https"
        or request.headers.get("x-forwarded-proto", "").lower() == "https"
    )
    response.set_cookie(
        key=SESSION_COOKIE,
        value=token,
        max_age=SESSION_TTL_SEC,
        httponly=True,
        samesite="lax",
        secure=is_https,
        path="/",
    )


def _save_memory_record(user_id: str, data: Dict[str, Any]) -> Dict[str, Any]:
    plate_id = str(data.get("plateId") or "").strip()[:64]
    if not plate_id:
        raise HTTPException(status_code=400, detail="Missing plateId.")
    mem_id = secrets.token_urlsafe(8)
    now_int = int(time.time())
    title = (str(data.get("title") or "").strip() or "Frosted glass note")[:80]
    backdrop = str(data.get("backdrop") or "midnight-train")[:40]
    view_mode = "mirrored" if data.get("viewMode") == "mirrored" else "real"
    has_video = 1 if data.get("hasVideo") else 0
    temp_c = int(data.get("tempC", -4))
    share_url = str(data.get("shareUrl") or f"/?plate={plate_id}")[:300]

    _db_exec(
        """
        INSERT INTO memories (id, user_id, plate_id, title, backdrop, view_mode, has_video, temp_c, share_url, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id, plate_id) DO UPDATE SET
            title = excluded.title,
            view_mode = excluded.view_mode,
            has_video = GREATEST(memories.has_video, excluded.has_video),
            share_url = excluded.share_url
        """ if USE_POSTGRES else """
        INSERT INTO memories (id, user_id, plate_id, title, backdrop, view_mode, has_video, temp_c, share_url, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id, plate_id) DO UPDATE SET
            title = excluded.title,
            view_mode = excluded.view_mode,
            has_video = MAX(memories.has_video, excluded.has_video),
            share_url = excluded.share_url
        """,
        (mem_id, user_id, plate_id, title, backdrop, view_mode, has_video, temp_c, share_url, now_int),
    )
    row = _db_query_one(
        "SELECT * FROM memories WHERE user_id = ? AND plate_id = ?",
        (user_id, plate_id),
    )
    return {
        "id": row["id"],
        "plateId": row["plate_id"],
        "title": row["title"],
        "backdrop": row["backdrop"],
        "viewMode": row["view_mode"],
        "hasVideo": bool(row["has_video"]),
        "tempC": row["temp_c"],
        "shareUrl": row["share_url"],
        "createdAt": row["created_at"],
    }


def sanitize_plate_id(plate_id: str) -> str:
    safe = "".join(c for c in plate_id if c.isalnum() or c in "-_")
    if not safe or safe != plate_id or len(safe) > 64:
        raise HTTPException(status_code=400, detail="Invalid plate ID.")
    return safe


def cleanup_expired_plates(force: bool = False) -> int:
    global _last_cleanup_ts
    now = time.time()
    if not force and (now - _last_cleanup_ts) < CLEANUP_INTERVAL_SEC:
        return 0
    _last_cleanup_ts = now

    now_int = int(now)
    rows = _db_query_all("SELECT plate_id FROM plates WHERE expires_at < ?", (now_int,))
    expired_ids = [r["plate_id"] for r in rows]
    if expired_ids:
        _db_exec("DELETE FROM plates WHERE expires_at < ?", (now_int,))
        if USE_POSTGRES:
            for pid in expired_ids:
                _db_exec("DELETE FROM media_blobs WHERE plate_id = ?", (pid,))

    for pid in expired_ids:
        plate_dir = UPLOADS_DIR / pid
        if plate_dir.exists():
            shutil.rmtree(plate_dir, ignore_errors=True)

    if expired_ids:
        logger.info("expired_plates_purged", extra={"count": len(expired_ids)})
        metrics.add_metric(
            name="ExpiredPlatesPurged", unit=MetricUnit.Count, value=len(expired_ids)
        )
        metrics.flush_metrics()
    return len(expired_ids)


def save_plate(plate: Dict[str, Any]) -> None:
    plate_id = plate["plateId"]
    created_at = int(plate["createdAt"])
    expires_at = int(plate["policy"]["expiresAt"])
    payload_str = json.dumps(plate)
    _db_exec(
        """
        INSERT INTO plates (plate_id, data_json, created_at, expires_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(plate_id) DO UPDATE SET
            data_json = excluded.data_json,
            expires_at = excluded.expires_at
        """,
        (plate_id, payload_str, created_at, expires_at),
    )


def load_plate(plate_id: str) -> Dict[str, Any]:
    cleanup_expired_plates()
    safe_id = sanitize_plate_id(plate_id)
    row = _db_query_one(
        "SELECT data_json FROM plates WHERE plate_id = ?", (safe_id,)
    )
    if not row:
        raise HTTPException(
            status_code=404, detail="Fog plate not found or melted away."
        )
    return json.loads(row["data_json"])


def normalize_mime(content_type: str) -> str:
    return (content_type or "").split(";")[0].strip().lower()


async def stream_upload_to_file(
    request: Request,
    dest_path: Path,
    max_bytes: int,
) -> int:
    """Stream request body in chunks to disk while enforcing max_bytes."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_suffix(dest_path.suffix + ".part")
    total = 0
    try:
        with tmp_path.open("wb") as fh:
            async for chunk in request.stream():
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail=f"Upload exceeds limit of {max_bytes // (1024 * 1024)} MB.",
                    )
                fh.write(chunk)
        if total == 0:
            raise HTTPException(status_code=400, detail="Empty upload body.")
        tmp_path.replace(dest_path)
        return total
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


# ---------------------------------------------------------------------------
# AWS Cedar Authorization
# ---------------------------------------------------------------------------
def evaluate_cedar(
    plate: Dict[str, Any], action: str, principal: str = 'Guest::"invitee"'
) -> Dict[str, Any]:
    t0 = time.perf_counter()
    policy_cfg = plate.get("policy", {})
    plate_id = plate["plateId"]

    entities = [
        {
            "uid": {"type": "FogPlate", "id": plate_id},
            "attrs": {
                "allowOtherSide": bool(policy_cfg.get("allowOtherSide", True)),
                "allowSenderView": bool(policy_cfg.get("allowSenderView", True)),
                "allowPostcard": bool(policy_cfg.get("allowPostcard", True)),
                "expiresAt": int(
                    policy_cfg.get("expiresAt", int(time.time()) + 86400)
                ),
            },
            "parents": [],
        },
        {"uid": {"type": "Guest", "id": "invitee"}, "attrs": {}, "parents": []},
        {"uid": {"type": "Creator", "id": "owner"}, "attrs": {}, "parents": []},
    ]

    req = {
        "principal": principal,
        "action": f'Action::"{action}"',
        "resource": f'FogPlate::"{plate_id}"',
        "context": {"now": int(time.time())},
    }

    result = is_authorized(req, CEDAR_POLICIES, json.dumps(entities))
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 3)
    allowed = result.decision == Decision.Allow
    reasons = list(getattr(result.diagnostics, "reasons", []) or [])
    errors = [str(e) for e in (getattr(result.diagnostics, "errors", []) or [])]

    logger.info(
        "aws_cedar_evaluation",
        extra={
            "plate_id": plate_id,
            "principal": principal,
            "action": action,
            "decision": "ALLOW" if allowed else "DENY",
            "matched_policies": reasons,
            "latency_ms": elapsed_ms,
        },
    )
    metrics.add_metric(
        name=f"Cedar{'Allow' if allowed else 'Deny'}",
        unit=MetricUnit.Count,
        value=1,
    )
    metrics.flush_metrics()

    return {
        "allowed": allowed,
        "decision": "ALLOW" if allowed else "DENY",
        "action": action,
        "principal": principal,
        "matchedPolicies": reasons,
        "errors": errors,
        "latencyMs": elapsed_ms,
    }


# ---------------------------------------------------------------------------
# FastAPI App
# ---------------------------------------------------------------------------
app = FastAPI(title="FrostPlate — Winter Glass Memories")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "engine": "aws-cedar-powertools",
        "database": "postgres" if USE_POSTGRES else "sqlite",
    }


# ---------------------------------------------------------------------------
# Optional Auth & Frozen Memories
# ---------------------------------------------------------------------------
@app.get("/api/auth/me")
async def auth_me(request: Request):
    return {"user": get_optional_user(request)}


@app.post("/api/auth/register")
async def auth_register(payload: Dict[str, Any], request: Request):
    email = str(payload.get("email") or "").strip().lower()[:120]
    password = str(payload.get("password") or "")
    display_name = str(payload.get("displayName") or "").strip()[:40]

    if not EMAIL_RE.match(email):
        raise HTTPException(status_code=400, detail="Please enter a valid email address.")
    if len(password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters.")
    if not display_name:
        display_name = email.split("@")[0][:40]

    user_id = secrets.token_urlsafe(10)
    salt_hex = secrets.token_hex(16)
    pw_hash = _hash_password(password, salt_hex)
    now_int = int(time.time())

    existing = _db_query_one("SELECT id FROM users WHERE email = ?", (email,))
    if existing:
        raise HTTPException(status_code=409, detail="An account with this email already exists.")
    _db_exec(
        """
        INSERT INTO users (id, email, display_name, password_salt, password_hash, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (user_id, email, display_name, salt_hex, pw_hash, now_int),
    )

    token = _create_session(user_id)
    user = {
        "id": user_id,
        "email": email,
        "displayName": display_name,
        "createdAt": now_int,
    }
    resp = JSONResponse({"user": user, "token": token})
    _set_session_cookie(resp, token, request)
    return resp


@app.post("/api/auth/login")
async def auth_login(payload: Dict[str, Any], request: Request):
    email = str(payload.get("email") or "").strip().lower()[:120]
    password = str(payload.get("password") or "")
    if not email or not password:
        raise HTTPException(status_code=400, detail="Email and password are required.")

    row = _db_query_one(
        "SELECT id, email, display_name, password_salt, password_hash, created_at FROM users WHERE email = ?",
        (email,),
    )

    if not row:
        raise HTTPException(status_code=401, detail="Invalid email or password.")
    expected = _hash_password(password, row["password_salt"])
    if not hmac.compare_digest(expected, row["password_hash"]):
        raise HTTPException(status_code=401, detail="Invalid email or password.")

    token = _create_session(row["id"])
    user = {
        "id": row["id"],
        "email": row["email"],
        "displayName": row["display_name"],
        "createdAt": row["created_at"],
    }
    resp = JSONResponse({"user": user, "token": token})
    _set_session_cookie(resp, token, request)
    return resp


@app.post("/api/auth/logout")
async def auth_logout(request: Request):
    token = _extract_session_token(request)
    if token:
        _db_exec("DELETE FROM sessions WHERE token_hash = ?", (_hash_token(token),))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(key=SESSION_COOKIE, path="/")
    return resp


@app.get("/api/memories")
async def list_memories(request: Request):
    user = require_user(request)
    rows = _db_query_all(
        "SELECT * FROM memories WHERE user_id = ? ORDER BY created_at DESC LIMIT 100",
        (user["id"],),
    )
    items = [
        {
            "id": r["id"],
            "plateId": r["plate_id"],
            "title": r["title"],
            "backdrop": r["backdrop"],
            "viewMode": r["view_mode"],
            "hasVideo": bool(r["has_video"]),
            "tempC": r["temp_c"],
            "shareUrl": r["share_url"],
            "createdAt": r["created_at"],
        }
        for r in rows
    ]
    return {"memories": items}


@app.post("/api/memories")
async def save_memory(payload: Dict[str, Any], request: Request):
    user = require_user(request)
    item = _save_memory_record(user["id"], payload)
    return {"memory": item}


@app.delete("/api/memories/{memory_id}")
async def delete_memory(memory_id: str, request: Request):
    user = require_user(request)
    deleted = _db_exec(
        "DELETE FROM memories WHERE id = ? AND user_id = ?",
        (memory_id, user["id"]),
    )
    if not deleted:
        raise HTTPException(status_code=404, detail="Memory not found.")
    return {"ok": True}


@app.get("/api/policy-source")
async def get_policy_source():
    return Response(content=CEDAR_POLICIES, media_type="text/plain")


@app.get("/api/media-proxy")
async def media_proxy(url: str = Query(..., description="Royalty-free media URL")):
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or parsed.hostname not in PROXY_ALLOWED_HOSTS:
        raise HTTPException(status_code=400, detail="URL host not permitted by proxy.")

    cache_key = hashlib.sha256(url.encode("utf-8")).hexdigest()
    meta_path = CACHE_DIR / f"{cache_key}.json"
    data_path = CACHE_DIR / f"{cache_key}.bin"

    if data_path.exists() and meta_path.exists():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        return FileResponse(
            data_path,
            media_type=meta.get("content_type", "application/octet-stream"),
            headers={
                "Access-Control-Allow-Origin": "*",
                "Cache-Control": "public, max-age=86400",
            },
        )

    try:
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            ctype = normalize_mime(resp.headers.get("content-type", ""))
            if not (ctype.startswith("image/") or ctype.startswith("video/")):
                raise HTTPException(status_code=415, detail="Unsupported proxied media type.")
            if len(resp.content) > MAX_VIDEO_BYTES:
                raise HTTPException(status_code=413, detail="Proxied media exceeds size limit.")
            data_path.write_bytes(resp.content)
            meta_path.write_text(json.dumps({"content_type": ctype, "url": url}), encoding="utf-8")
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("media_proxy_error", extra={"url": url, "error": str(exc)})
        raise HTTPException(status_code=502, detail="Unable to fetch remote media.")

    return FileResponse(
        data_path,
        media_type=ctype,
        headers={
            "Access-Control-Allow-Origin": "*",
            "Cache-Control": "public, max-age=86400",
        },
    )


@app.post("/api/plates")
async def create_plate(payload: Dict[str, Any]):
    cleanup_expired_plates()
    plate_id = secrets.token_urlsafe(8)
    now = int(time.time())
    ttl_hours = int(payload.get("ttlHours", 24))
    expires_at = now + max(1, min(ttl_hours, 168)) * 3600

    view_mode = payload.get("viewMode", "real")
    if view_mode not in ("real", "mirrored"):
        view_mode = "real"
    is_mirrored_only = view_mode == "mirrored"

    frame_preset = payload.get("framePreset", "frameless")
    if frame_preset not in ("frameless", "wood", "arch", "custom"):
        frame_preset = "frameless"

    overlay_blend = payload.get("overlayBlendMode", "normal")
    if overlay_blend not in ("normal", "multiply", "screen"):
        overlay_blend = "normal"

    plate = {
        "plateId": plate_id,
        "senderName": (payload.get("senderName") or "A Warm Friend").strip()[:40],
        "note": str(payload.get("note") or "").strip()[:300],
        "backdrop": str(payload.get("backdrop", "midnight-train"))[:40],
        "nightLevel": max(0.0, min(1.0, float(payload.get("nightLevel", 0.72)))),
        "tempC": int(payload.get("tempC", -4)),
        "viewMode": view_mode,
        "framePreset": frame_preset,
        "overlayOpacity": max(0.0, min(1.0, float(payload.get("overlayOpacity", 0.9)))),
        "overlayBlendMode": overlay_blend,
        "fogPolygons": payload.get("fogPolygons", [])[:60],
        "strokes": payload.get("strokes", [])[:25000],
        "durationSec": max(1.0, min(180.0, float(payload.get("durationSec", 4.0)))),
        "hasVideo": False,
        "videoMimeType": payload.get("videoMimeType", "video/webm"),
        "hasCustomBackdrop": False,
        "customBackdropMime": None,
        "customBackdropKind": None,
        "hasCustomOverlay": False,
        "customOverlayMime": None,
        "createdAt": now,
        "policy": {
            "allowOtherSide": True if is_mirrored_only else bool(payload.get("allowOtherSide", True)),
            "allowSenderView": False if is_mirrored_only else bool(payload.get("allowSenderView", True)),
            "allowPostcard": bool(payload.get("allowPostcard", True)),
            "expiresAt": expires_at,
        },
    }

    save_plate(plate)

    logger.info(
        "fog_plate_created",
        extra={
            "plate_id": plate_id,
            "backdrop": plate["backdrop"],
            "view_mode": view_mode,
            "frame_preset": frame_preset,
            "fog_patches": len(plate["fogPolygons"]),
            "stroke_points": len(plate["strokes"]),
        },
    )
    metrics.add_metric(name="FogPlatesCreated", unit=MetricUnit.Count, value=1)
    metrics.flush_metrics()

    return {"plateId": plate_id, "policy": plate["policy"]}


@app.post("/api/plates/{plate_id}/video")
async def upload_video(plate_id: str, request: Request):
    plate = load_plate(plate_id)
    mime = normalize_mime(request.headers.get("content-type", "video/webm"))
    ext = ALLOWED_VIDEO_MIMES.get(mime)
    if not ext:
        raise HTTPException(
            status_code=415, detail=f"Unsupported video MIME type: {mime}"
        )

    if USE_POSTGRES:
        data = await _read_upload_bytes(request, MAX_VIDEO_BYTES)
        size = _save_media_blob(plate["plateId"], "video", mime, data)
        vname = f"video{ext}"
    else:
        dest = UPLOADS_DIR / plate["plateId"] / f"video{ext}"
        size = await stream_upload_to_file(request, dest, MAX_VIDEO_BYTES)
        vname = dest.name

    plate["hasVideo"] = True
    plate["videoFile"] = vname
    plate["videoMimeType"] = mime
    save_plate(plate)

    logger.info(
        "fog_plate_video_saved",
        extra={"plate_id": plate["plateId"], "bytes": size, "mime": mime},
    )
    return {"ok": True, "bytes": size}


@app.post("/api/plates/{plate_id}/backdrop")
async def upload_custom_backdrop(plate_id: str, request: Request):
    plate = load_plate(plate_id)
    mime = normalize_mime(request.headers.get("content-type", ""))
    if mime in ALLOWED_IMAGE_MIMES:
        ext = ALLOWED_IMAGE_MIMES[mime]
        kind = "image"
        limit = MAX_IMAGE_BYTES
    elif mime in ALLOWED_VIDEO_MIMES:
        ext = ALLOWED_VIDEO_MIMES[mime]
        kind = "video"
        limit = MAX_BACKDROP_VIDEO_BYTES
    else:
        raise HTTPException(
            status_code=415, detail=f"Unsupported backdrop MIME type: {mime}"
        )

    if USE_POSTGRES:
        data = await _read_upload_bytes(request, limit)
        size = _save_media_blob(plate["plateId"], "backdrop", mime, data)
        bname = f"backdrop{ext}"
    else:
        dest = UPLOADS_DIR / plate["plateId"] / f"backdrop{ext}"
        size = await stream_upload_to_file(request, dest, limit)
        bname = dest.name

    plate["hasCustomBackdrop"] = True
    plate["customBackdropFile"] = bname
    plate["customBackdropMime"] = mime
    plate["customBackdropKind"] = kind
    plate["backdrop"] = "custom"
    save_plate(plate)

    logger.info(
        "fog_plate_backdrop_saved",
        extra={"plate_id": plate["plateId"], "bytes": size, "mime": mime, "kind": kind},
    )
    return {"ok": True, "bytes": size, "kind": kind}


@app.post("/api/plates/{plate_id}/overlay")
async def upload_custom_overlay(plate_id: str, request: Request):
    plate = load_plate(plate_id)
    mime = normalize_mime(request.headers.get("content-type", ""))
    ext = ALLOWED_IMAGE_MIMES.get(mime)
    if not ext:
        raise HTTPException(
            status_code=415, detail=f"Unsupported overlay MIME type: {mime}"
        )

    if USE_POSTGRES:
        data = await _read_upload_bytes(request, MAX_IMAGE_BYTES)
        size = _save_media_blob(plate["plateId"], "overlay", mime, data)
        oname = f"overlay{ext}"
    else:
        dest = UPLOADS_DIR / plate["plateId"] / f"overlay{ext}"
        size = await stream_upload_to_file(request, dest, MAX_IMAGE_BYTES)
        oname = dest.name

    plate["hasCustomOverlay"] = True
    plate["customOverlayFile"] = oname
    plate["customOverlayMime"] = mime
    plate["framePreset"] = "custom"
    save_plate(plate)

    logger.info(
        "fog_plate_overlay_saved",
        extra={"plate_id": plate["plateId"], "bytes": size, "mime": mime},
    )
    return {"ok": True, "bytes": size}


@app.get("/api/plates/{plate_id}")
async def get_plate(plate_id: str):
    plate = load_plate(plate_id)
    auth_other = evaluate_cedar(plate, "viewOtherSide")
    auth_flip = evaluate_cedar(plate, "flipToSenderView")
    auth_print = evaluate_cedar(plate, "printPostcard")

    if not auth_other["allowed"] and not auth_flip["allowed"]:
        raise HTTPException(
            status_code=403,
            detail={"message": "Access denied by AWS Cedar policy.", "cedar": auth_other},
        )

    pid = plate["plateId"]
    return {
        **plate,
        "videoUrl": f"/api/plates/{pid}/video" if plate.get("hasVideo") else None,
        "customBackdropUrl": f"/api/plates/{pid}/backdrop" if plate.get("hasCustomBackdrop") else None,
        "customOverlayUrl": f"/api/plates/{pid}/overlay" if plate.get("hasCustomOverlay") else None,
        "cedarAudit": {
            "viewOtherSide": auth_other,
            "flipToSenderView": auth_flip,
            "printPostcard": auth_print,
        },
    }


@app.get("/api/plates/{plate_id}/authorize")
async def authorize_action(plate_id: str, action: str):
    plate = load_plate(plate_id)
    return evaluate_cedar(plate, action)


@app.get("/api/plates/{plate_id}/video")
async def get_video(plate_id: str, request: Request):
    plate = load_plate(plate_id)
    auth = evaluate_cedar(plate, "viewOtherSide")
    if not auth["allowed"]:
        raise HTTPException(
            status_code=403, detail="Video access blocked by policy."
        )

    if USE_POSTGRES:
        blob = _load_media_blob(plate["plateId"], "video")
        if not blob:
            raise HTTPException(status_code=404, detail="No webcam clip attached.")
        return _build_media_response(
            blob["data"],
            blob["mime_type"] or plate.get("videoMimeType", "video/webm"),
            request,
        )

    vfile = plate.get("videoFile")
    path = UPLOADS_DIR / plate["plateId"] / vfile if vfile else None
    if not path or not path.exists():
        raise HTTPException(status_code=404, detail="No webcam clip attached.")
    return FileResponse(
        path,
        media_type=plate.get("videoMimeType", "video/webm"),
        headers={
            "Accept-Ranges": "bytes",
            "Cache-Control": "public, max-age=3600",
        },
    )


@app.get("/api/plates/{plate_id}/backdrop")
async def get_custom_backdrop(plate_id: str, request: Request):
    plate = load_plate(plate_id)
    if USE_POSTGRES:
        blob = _load_media_blob(plate["plateId"], "backdrop")
        if not blob:
            raise HTTPException(status_code=404, detail="No custom backdrop attached.")
        return _build_media_response(
            blob["data"],
            blob["mime_type"] or plate.get("customBackdropMime", "application/octet-stream"),
            request,
        )

    bfile = plate.get("customBackdropFile")
    path = UPLOADS_DIR / plate["plateId"] / bfile if bfile else None
    if not path or not path.exists():
        raise HTTPException(status_code=404, detail="No custom backdrop attached.")
    return FileResponse(
        path,
        media_type=plate.get("customBackdropMime", "application/octet-stream"),
    )


@app.get("/api/plates/{plate_id}/overlay")
async def get_custom_overlay(plate_id: str, request: Request):
    plate = load_plate(plate_id)
    if USE_POSTGRES:
        blob = _load_media_blob(plate["plateId"], "overlay")
        if not blob:
            raise HTTPException(status_code=404, detail="No custom window overlay attached.")
        return _build_media_response(
            blob["data"],
            blob["mime_type"] or plate.get("customOverlayMime", "image/png"),
            request,
        )

    ofile = plate.get("customOverlayFile")
    path = UPLOADS_DIR / plate["plateId"] / ofile if ofile else None
    if not path or not path.exists():
        raise HTTPException(status_code=404, detail="No custom window overlay attached.")
    return FileResponse(
        path,
        media_type=plate.get("customOverlayMime", "image/png"),
    )


@app.get("/")
async def serve_index():
    return FileResponse(STATIC_DIR / "index.html")


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
