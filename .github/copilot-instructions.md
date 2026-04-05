# EYC Calendar Mirror — Copilot Instructions

## Project Overview

Calendar synchronization platform for **Encinal Yacht Club (EYC)** in Alameda, CA.
Two major components:

1. **Scraper/Sync service** (containerized) — scrapes events from Encinal.org and JibeSet.net, upserts them into Google Calendar with dedup, coloring, and detail-page enrichment.
2. **Subscription portal** (built, live at `eyc.bjg.pub`) — a FastAPI web app where members enter their email and subscribe to one or more shared Google Calendars. QR codes at the club link to this page.

## Architecture

### Scraper/Sync Service
- **Language**: Python 3.11
- **Runtime**: Docker container running hourly via `entrypoint.sh` sleep loop
- **Google API**: OAuth (user credentials via `credentials.json` + `token.json`), Calendar v3
- **Sources**: Encinal.org (.NET CMS calendar page), JibeSet.net (race listing table)
- **Config**: `config.yaml` — calendar IDs, logging, scraper settings, colors
- **Deploy**: `docker compose up -d` (service: `eyc-encinal-sync`)

### Subscription Portal
- **Frontend**: Mobile-first HTML page (Jinja2 template) served at `eyc.bjg.pub`
- **Backend**: Python FastAPI (`portal/app.py`), served via uvicorn
- **Auth**: Google Service Account (NOT OAuth user flow) — needs "Make changes and manage sharing" on each calendar
- **Storage**: SQLite (`portal/data/subscribers.db`) — tracks which emails are subscribed to which calendars
- **Delivery**: `calendar.acl.insert` via Google Calendar API — adds user as `reader`; Google sends the invite email automatically
- **Deploy**: `docker compose up -d` (service: `eyc-subscription-portal`, port 8080)

## The Four Calendars

| Key        | Calendar Name | Content                                                                  |
|------------|---------------|--------------------------------------------------------------------------|
| `general`  | General       | Weekly Flyer, social events, dinners, club meetings. **No sailing, no races, no classes.** |
| `kids`     | Kid's         | Junior program, summer camps, youth sailing classes.                     |
| `races`    | Races         | Regattas, beer can races, series standings, race committee dates.        |
| `harbor`   | Harbor        | Dock maintenance, pump-out status, work parties, harbor master alerts.   |

Calendar IDs are configured in two places:
- **Scraper**: `config.yaml` under `calendars:` — used by `main.py`
- **Portal**: environment variables (`GENERAL_CALENDAR_ID`, `KIDS_CALENDAR_ID`, etc.) — read by `portal/app.py`

**Both General and Kid's (Juniors) exist today.** Races and Harbor still need to be created.

### Scraper calendar config (`config.yaml`)
```yaml
calendars:
  juniors_calendar_id: "..."   # Kid's / Junior Program — EXISTS (note: "juniors" naming is legacy)
  general_calendar_id: "..."   # General — EXISTS
  # races_calendar_id: ""      # NOT YET CREATED — add ID here once you create the calendar
  # harbor_calendar_id: ""     # NOT YET CREATED — add ID here once you create the calendar
```

### Portal calendar config (environment variables / `.env`)
```
GENERAL_CALENDAR_ID=...@group.calendar.google.com   # EXISTS — same as general_calendar_id above
KIDS_CALENDAR_ID=...@group.calendar.google.com       # EXISTS — same as juniors_calendar_id above
RACES_CALENDAR_ID=                                   # NOT YET CREATED
HARBOR_CALENDAR_ID=                                  # NOT YET CREATED
```

> **Naming note**: The scraper uses the legacy key `juniors_calendar_id` while the portal uses `KIDS_CALENDAR_ID`. Both refer to the same Google Calendar. If you create the Races and Harbor calendars, add their IDs to both `config.yaml` and the portal `.env`.

### Creating the Missing Calendars
When ready, the owner must:
1. Go to Google Calendar web → "Other calendars" → "+" → "Create new calendar"
2. Name it (e.g., "EYC Races")
3. Copy the Calendar ID from Settings → Integrate Calendar
4. Add the ID to `config.yaml` under the appropriate key
5. Share the calendar with the Service Account email (for subscription portal) with "Make changes and manage sharing" permission

## Subscription Portal — Implementation

### User Flow
1. Member scans QR code (posted at the club) or navigates to `https://eyc.bjg.pub`
2. Sees a clean, mobile-responsive page with:
   - **Email input field** (required, validated)
   - **Checkboxes** for each calendar:
     - [x] General (Weekly Flyer, Social Events) — checked by default
     - [ ] Kid's (Junior Program & Camps) — available
     - [ ] Races (Regattas & Racing Schedule) — shows "Coming Soon" until `RACES_CALENDAR_ID` is set
     - [ ] Harbor (Maintenance & Dock Alerts) — shows "Coming Soon" until `HARBOR_CALENDAR_ID` is set
   - **"Subscribe & Sync"** button
3. Backend receives `{ email, selections: ['general', 'races', ...] }`
4. For each selected calendar with a configured ID, calls `calendar.acl.insert` with `role: 'reader'`
5. Saves email + selections + timestamp to local SQLite database (only for successfully subscribed calendars)
6. Shows success message with platform-specific help:
   - **Android**: "It's already there! Open your Calendar app and check the sidebar."
   - **iPhone**: "Open Google Calendar app, or sync your Google account in Settings > Calendar > Accounts."

### Backend (`portal/app.py` — FastAPI)

```python
CALENDAR_MAP = {
    "general": os.environ.get("GENERAL_CALENDAR_ID", ""),
    "kids":    os.environ.get("KIDS_CALENDAR_ID", ""),
    "races":   os.environ.get("RACES_CALENDAR_ID", ""),
    "harbor":  os.environ.get("HARBOR_CALENDAR_ID", ""),
}

@app.post("/subscribe")
@limiter.limit("10/minute")
async def subscribe(request: Request, body: SubscribeRequest) -> JSONResponse:
    active = [k for k in body.selections if CALENDAR_MAP.get(k)]
    # ... calls calendar_acl_insert for each active calendar ...
    # ... then upserts subscriber row to SQLite ...
```


### Subscriber Database Schema
```sql
CREATE TABLE subscribers (
    email         TEXT PRIMARY KEY,
    general_sub   BOOLEAN DEFAULT FALSE,
    kids_sub      BOOLEAN DEFAULT FALSE,
    races_sub     BOOLEAN DEFAULT FALSE,
    harbor_sub    BOOLEAN DEFAULT FALSE,
    subscribed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    last_updated  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
```

### Google Service Account Setup (for subscription portal)
1. Google Cloud Console → create project → enable Calendar API
2. Create **Service Account** → download JSON key → save as `portal/secrets/service-account.json` (gitignored)
3. Copy the service account email (e.g., `calendar-sub@project.iam.gserviceaccount.com`)
4. In Google Calendar web UI → share each of the 4 calendars with that service account email → grant **"Make changes and manage sharing"** permission
5. The service account can then call `acl.insert` without user-interactive OAuth

### Rate Limits
Google limits calendar sharing invites to ~100–200/day per standard Gmail account. For a Google Workspace account, limits are higher. Plan for batching if launch-day signups exceed this.

## Existing Scraper — Key Concepts

### Event Sources
- **Encinal.org** (`source_encinal.py`): Parses the .NET CMS calendar list page. Extracts date headers, time ranges, and event titles. Optionally follows detail-page links for richer descriptions. Source tag: `encinal`.
- **JibeSet.net** (`main.py` inline): Parses the "Next Race" HTML table. Extracts club name + regatta name → title format: `"<Club> — <Regatta>"`. Strips leading `"YYYY -"` from regatta names. Source tag: `jibeset`.

### Upsert Logic
- **Duplicate detection**: Match by summary (case-insensitive) + start/end within ±5 minutes, searched in a ±15-minute window. Two-pass: first with query filter, then fallback scan.
- **Diff & patch**: If existing event found but content differs (summary, location, description, times, source URL, color), it's patched in-place.
- **Post-run dedupe sweep**: Scans ±365 days for all configured calendar IDs, groups identical events, keeps the "best" copy (has source URL, longest description), deletes extras.

### Color Coding
Configured in `config.yaml` under `colors:`:
- `encinal_color_id`: e.g., `"7"` (peacock/teal)
- `jibeset_color_id`: e.g., `"11"` (tomato/red)
- `log_palette: true` to dump available Google Calendar color IDs to the log

### Routing
Currently routes to `juniors_calendar_id` if the word "juniors" appears anywhere in the event text; otherwise `general_calendar_id`. This will need expansion when the 4-calendar structure is fully implemented.

### Retry / Backoff
All Google Calendar API calls are wrapped in `_with_backoff()` — exponential backoff on HTTP 429, 500, 502, 503, 504. Up to 6 attempts (~63s total).

## File Map

### Scraper / Sync service

| File                 | Purpose                                                       |
|----------------------|---------------------------------------------------------------|
| `main.py`            | Entry point. Config loading, OAuth, JibeSet scraper, calendar upsert, dedupe sweep. |
| `source_encinal.py`  | Encinal.org scraper. Parses list page HTML, optionally fetches detail pages. |
| `config.yaml`        | All configuration: calendar IDs, scraper URLs, headers, colors, logging. |
| `credentials.json`   | Google OAuth client secret (gitignored). |
| `token.json`         | Cached OAuth token (gitignored, auto-generated). |
| `entrypoint.sh`      | Docker CMD. Runs `main.py` in a loop every 3600s. |
| `Dockerfile`         | Python 3.11-slim, installs deps, copies scraper app. |
| `docker-compose.yml` | Two services: `eyc-encinal-sync` (scraper) + `eyc-subscription-portal` (portal). |
| `requirements.txt`   | Scraper Python deps: google-api, dateutil, bs4, cloudscraper, etc. |

### Subscription portal (`portal/`)

| File                          | Purpose                                                         |
|-------------------------------|-----------------------------------------------------------------|
| `portal/app.py`               | FastAPI app. Routes: `GET /`, `POST /subscribe`, `GET /subscribers`, `GET /health`. |
| `portal/templates/index.html` | Jinja2 template. Mobile-first subscription form with 4 calendar checkboxes. |
| `portal/requirements.txt`     | Portal Python deps: fastapi, uvicorn, slowapi, email-validator, google-api, etc. |
| `portal/Dockerfile`           | Python 3.11-slim, runs uvicorn on port `$PORT` (default 8080). |
| `portal/.env.example`         | Template for environment variables (calendar IDs, service account path, admin key). |
| `portal/data/`                | Directory for `subscribers.db` SQLite file (gitignored). |
| `portal/secrets/`             | Directory for `service-account.json` key file (gitignored). |

## Security Rules
- **NEVER commit** `credentials.json` or `token.json` (scraper OAuth) — both are gitignored
- **NEVER commit** `portal/secrets/service-account.json` — gitignored
- Validate email input server-side before passing to Google API (portal uses `email-validator` + pydantic)
- Rate-limit the `/subscribe` endpoint — implemented via `slowapi` at 10 requests/minute per IP

## Timezone
Everything runs in `America/Los_Angeles`. Configured in `config.yaml` under `parsing.timezone` and as `TZ` env var in both Docker containers.

## Development Notes
- The scraper uses **OAuth user credentials** (interactive login flow). The subscription portal uses a **Service Account** — no browser flow needed.
- `cloudscraper` is optional but recommended for Encinal.org (their server returns 403 to plain `requests`). Set `use_cloudscraper: true` in config.
- The scraper container bind-mounts the project folder so `token.json`, `run.log`, and other state persist to the host filesystem.
- When adding new event sources, follow the existing pattern: return a list of dicts with keys `summary`, `description`, `location`, `start`, `end`, `url`, `detail_text`, `source_tag`.
- To start/stop either service independently: `docker compose up -d eyc-encinal-sync` or `docker compose up -d eyc-subscription-portal`.
