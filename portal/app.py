#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
EYC Calendar Mirror — Subscription Portal

Serves a mobile-first web page at / where EYC members can subscribe to
one or more shared Google Calendars by entering their email address.

Endpoints:
  GET  /           — Subscription page (HTML)
  POST /subscribe  — Subscribe to selected calendars (rate-limited 10/min/IP)
  GET  /health     — Health check
  GET  /subscribers — Admin: list all subscribers (requires X-Admin-Key header)
"""

import os
import re
import secrets
import sqlite3
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Optional

from dotenv import load_dotenv
from fastapi import FastAPI, Request, HTTPException, Header
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, field_validator
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address

try:
    from email_validator import validate_email, EmailNotValidError
    _HAS_EMAIL_VALIDATOR = True
except ImportError:
    _HAS_EMAIL_VALIDATOR = False

try:
    from google.oauth2 import service_account
    from googleapiclient.discovery import build
    from googleapiclient.errors import HttpError
    _HAS_GOOGLE = True
except ImportError:
    _HAS_GOOGLE = False

load_dotenv()

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Config from environment
# ---------------------------------------------------------------------------

# Ordered list of calendar keys — single source of truth for all calendar loops.
CALENDAR_KEYS: tuple[str, ...] = ("general", "kids", "races", "harbor")

# Which calendar is checked by default on the subscription form.
DEFAULT_CHECKED_KEY: str = "general"

CALENDAR_MAP: dict[str, str] = {
    "general": os.environ.get("GENERAL_CALENDAR_ID", ""),
    "kids":    os.environ.get("KIDS_CALENDAR_ID", ""),
    "races":   os.environ.get("RACES_CALENDAR_ID", ""),
    "harbor":  os.environ.get("HARBOR_CALENDAR_ID", ""),
}

# Display name and short description passed separately to the template.
CALENDAR_NAMES: dict[str, str] = {
    "general": "General",
    "kids":    "Kid's",
    "races":   "Races",
    "harbor":  "Harbor",
}

CALENDAR_DESCRIPTIONS: dict[str, str] = {
    "general": "Weekly Flyer & Social Events",
    "kids":    "Junior Program & Camps",
    "races":   "Regattas & Racing Schedule",
    "harbor":  "Maintenance & Dock Alerts",
}

SERVICE_ACCOUNT_FILE = os.environ.get(
    "SERVICE_ACCOUNT_FILE",
    os.path.join(os.path.dirname(__file__), "secrets", "service-account.json"),
)
DB_PATH = os.environ.get(
    "DB_PATH",
    os.path.join(os.path.dirname(__file__), "data", "subscribers.db"),
)
ADMIN_API_KEY = os.environ.get("ADMIN_API_KEY", "")
GOOGLE_SCOPES = ["https://www.googleapis.com/auth/calendar"]

# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------
def init_db() -> None:
    """Create the subscribers table if it does not already exist."""
    db_dir = os.path.dirname(DB_PATH)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS subscribers (
                email         TEXT PRIMARY KEY,
                general_sub   BOOLEAN NOT NULL DEFAULT 0,
                kids_sub      BOOLEAN NOT NULL DEFAULT 0,
                races_sub     BOOLEAN NOT NULL DEFAULT 0,
                harbor_sub    BOOLEAN NOT NULL DEFAULT 0,
                subscribed_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                last_updated  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.commit()


def upsert_subscriber(email: str, selections: list[str]) -> None:
    """Insert or update a subscriber row for `email`."""
    now = datetime.now(timezone.utc).isoformat()
    row = {
        "email":       email,
        "general_sub": int("general" in selections),
        "kids_sub":    int("kids"    in selections),
        "races_sub":   int("races"   in selections),
        "harbor_sub":  int("harbor"  in selections),
        "now":         now,
    }
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            INSERT INTO subscribers
                (email, general_sub, kids_sub, races_sub, harbor_sub,
                 subscribed_at, last_updated)
            VALUES
                (:email, :general_sub, :kids_sub, :races_sub, :harbor_sub,
                 :now, :now)
            ON CONFLICT(email) DO UPDATE SET
                general_sub  = excluded.general_sub,
                kids_sub     = excluded.kids_sub,
                races_sub    = excluded.races_sub,
                harbor_sub   = excluded.harbor_sub,
                last_updated = excluded.last_updated
        """, row)
        conn.commit()


def list_subscribers() -> list[dict]:
    """Return all subscriber rows as a list of dicts."""
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM subscribers ORDER BY subscribed_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Google Calendar
# ---------------------------------------------------------------------------
def get_calendar_service():
    """Build and return an authenticated Google Calendar API service."""
    if not _HAS_GOOGLE:
        raise RuntimeError("google-api-python-client is not installed")
    if not os.path.exists(SERVICE_ACCOUNT_FILE):
        raise RuntimeError(
            f"Service account key not found: {SERVICE_ACCOUNT_FILE}. "
            "Set SERVICE_ACCOUNT_FILE env var or place the key at the default path."
        )
    creds = service_account.Credentials.from_service_account_file(
        SERVICE_ACCOUNT_FILE,
        scopes=GOOGLE_SCOPES,
    )
    return build("calendar", "v3", credentials=creds, cache_discovery=False)


def calendar_acl_insert(service, calendar_id: str, email: str) -> None:
    """
    Add *email* as a reader on *calendar_id*.

    A 409 Conflict (already subscribed) is treated as success.
    All other HTTP errors are re-raised.
    """
    try:
        service.acl().insert(
            calendarId=calendar_id,
            body={
                "role": "reader",
                "scope": {"type": "user", "value": email},
            },
            sendNotifications=True,
        ).execute()
        log.info("[acl] Added %s to calendar %s", email, calendar_id)
    except HttpError as exc:
        if exc.resp.status == 409:
            log.info("[acl] %s already subscribed to %s — treating as success", email, calendar_id)
            return
        raise


# ---------------------------------------------------------------------------
# Email validation
# ---------------------------------------------------------------------------
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _validate_email(raw: str) -> str:
    """Return the normalised email address, or raise ValueError."""
    if _HAS_EMAIL_VALIDATOR:
        try:
            info = validate_email(raw, check_deliverability=False)
            return info.normalized
        except EmailNotValidError as exc:
            raise ValueError(str(exc)) from exc
    # Fallback: simple regex when email-validator is not installed
    cleaned = raw.strip().lower()
    if not _EMAIL_RE.match(cleaned):
        raise ValueError(f"Invalid email address: {raw!r}")
    return cleaned


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------
limiter = Limiter(key_func=get_remote_address, default_limits=["200/day"])


@asynccontextmanager
async def lifespan(application: FastAPI):
    """Startup / shutdown lifecycle."""
    init_db()
    log.info("[portal] Database ready at %s", DB_PATH)
    configured = [k for k, v in CALENDAR_MAP.items() if v]
    missing = [k for k, v in CALENDAR_MAP.items() if not v]
    log.info("[portal] Configured calendars: %s", configured or "(none)")
    if missing:
        log.warning("[portal] Calendars with no ID (will show as 'Coming Soon'): %s", missing)
    if not ADMIN_API_KEY:
        log.warning("[portal] ADMIN_API_KEY not set — /subscribers endpoint is disabled")
    yield


app = FastAPI(
    title="EYC Calendar Subscription Portal",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

templates = Jinja2Templates(
    directory=os.path.join(os.path.dirname(__file__), "templates")
)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
async def index(request: Request) -> HTMLResponse:
    """Render the subscription page."""
    calendars = [
        {
            "key":         key,
            "name":        CALENDAR_NAMES[key],
            "description": CALENDAR_DESCRIPTIONS[key],
            "available":   bool(CALENDAR_MAP.get(key)),
            "checked":     key == DEFAULT_CHECKED_KEY,
        }
        for key in CALENDAR_KEYS
    ]
    return templates.TemplateResponse(
        "index.html",
        {"request": request, "calendars": calendars},
    )


class SubscribeRequest(BaseModel):
    email: str
    selections: list[str]

    @field_validator("email")
    @classmethod
    def email_must_be_valid(cls, v: str) -> str:
        try:
            return _validate_email(v)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc

    @field_validator("selections")
    @classmethod
    def selections_must_be_non_empty(cls, v: list[str]) -> list[str]:
        filtered = [s for s in v if s in CALENDAR_KEYS]
        if not filtered:
            raise ValueError("At least one valid calendar selection is required")
        return filtered


@app.post("/subscribe")
@limiter.limit("10/minute")
async def subscribe(request: Request, body: SubscribeRequest) -> JSONResponse:
    """
    Subscribe the provided email to the selected Google Calendars.

    Rate-limited to 10 requests per minute per IP.
    """
    email = body.email

    # Only process calendars that have a configured ID
    active = [k for k in body.selections if CALENDAR_MAP.get(k)]
    skipped = [k for k in body.selections if not CALENDAR_MAP.get(k)]
    if skipped:
        log.warning("[subscribe] Skipping unconfigured calendar(s): %s", skipped)

    if not active:
        return JSONResponse(
            status_code=200,
            content={
                "status": "ok",
                "subscribed": [],
                "message": "None of the selected calendars are available yet. Check back soon!",
            },
        )

    # Call Google Calendar API
    subscribed: list[str] = []
    failed: list[str] = []

    try:
        service = get_calendar_service()
    except Exception as exc:
        log.error("[subscribe] Could not build Calendar service: %s", exc)
        raise HTTPException(
            status_code=500,
            detail="Calendar service is temporarily unavailable. Please try again later.",
        ) from exc

    for key in active:
        cal_id = CALENDAR_MAP[key]
        try:
            calendar_acl_insert(service, cal_id, email)
            subscribed.append(key)
        except Exception as exc:
            log.error("[subscribe] Failed to add %s to calendar %s: %s", email, key, exc)
            failed.append(key)

    if failed and not subscribed:
        raise HTTPException(
            status_code=500,
            detail="Failed to subscribe to the requested calendars. Please try again.",
        )

    # Persist to DB only for successfully subscribed calendars
    if subscribed:
        upsert_subscriber(email, subscribed)
        log.info("[subscribe] Saved subscriber %s -> %s", email, subscribed)

    return JSONResponse(
        status_code=200,
        content={
            "status": "ok",
            "subscribed": subscribed,
            "failed": failed,
        },
    )


@app.get("/subscribers")
async def subscribers_list(
    x_admin_key: Optional[str] = Header(default=None),
) -> dict:
    """
    Return all subscribers (admin only).

    Requires the ``X-Admin-Key`` header to match ADMIN_API_KEY.
    """
    if not ADMIN_API_KEY:
        raise HTTPException(status_code=503, detail="Admin endpoint not configured")
    if not x_admin_key or not secrets.compare_digest(x_admin_key, ADMIN_API_KEY):
        raise HTTPException(status_code=401, detail="Unauthorized")
    return {"subscribers": list_subscribers()}


@app.get("/health")
async def health() -> dict:
    """Simple health check endpoint."""
    return {"status": "ok"}
