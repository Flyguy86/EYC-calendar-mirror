# EYC Calendar Mirror — Copilot Instructions

## Project Overview

Calendar synchronization platform for **Encinal Yacht Club (EYC)** in Alameda, CA.
Two major components:

1. **Scraper/Sync service** (existing, containerized) — scrapes events from Encinal.org and JibeSet.net, upserts them into Google Calendar with dedup, coloring, and detail-page enrichment.
2. **Subscription portal** (planned, not yet built) — a web app at `eyc.bjg.pub` where members enter their email and subscribe to one or more shared Google Calendars. QR codes at the club link to this page.

## Architecture

### Current: Scraper/Sync Service
- **Language**: Python 3.11
- **Runtime**: Docker container running hourly via `entrypoint.sh` sleep loop
- **Google API**: OAuth (user credentials via `credentials.json` + `token.json`), Calendar v3
- **Sources**: Encinal.org (.NET CMS calendar page), JibeSet.net (race listing table)
- **Config**: `config.yaml` — calendar IDs, logging, scraper settings, colors
- **Deploy**: `docker compose up -d` (single service: `eyc-encinal-sync`)

### Planned: Subscription Portal
- **Frontend**: Simple mobile-first HTML page served at `eyc.bjg.pub`
- **Backend**: Node.js (Express) or Python (Flask/FastAPI) — TBD
- **Auth**: Google Service Account (NOT OAuth user flow) — needs "Make changes and manage sharing" on each calendar
- **Storage**: SQLite or flat file — tracks which emails are subscribed to which calendars
- **Delivery**: `calendar.acl.insert` via Google Calendar API — adds user as `reader`; Google sends the invite email automatically

## The Four Calendars

| Key        | Calendar Name | Content                                                                  |
|------------|---------------|--------------------------------------------------------------------------|
| `general`  | General       | Weekly Flyer, social events, dinners, club meetings. **No sailing, no races, no classes.** |
| `kids`     | Kid's         | Junior program, summer camps, youth sailing classes.                     |
| `races`    | Races         | Regattas, beer can races, series standings, race committee dates.        |
| `harbor`   | Harbor        | Dock maintenance, pump-out status, work parties, harbor master alerts.   |

Calendar IDs are configured in `config.yaml` under `calendars:`. **Only General exists today** — the other 3 must be created in Google Calendar and their IDs added to config as they become available.

### Current calendar config
```yaml
calendars:
  juniors_calendar_id: "..."   # maps to Kid's — EXISTS (used by scraper)
  general_calendar_id: "..."   # maps to General — EXISTS
  # races_calendar_id: ""      # NOT YET CREATED — placeholder
  # harbor_calendar_id: ""     # NOT YET CREATED — placeholder
```

### Creating the Missing Calendars
When ready, the owner must:
1. Go to Google Calendar web → "Other calendars" → "+" → "Create new calendar"
2. Name it (e.g., "EYC Races")
3. Copy the Calendar ID from Settings → Integrate Calendar
4. Add the ID to `config.yaml` under the appropriate key
5. Share the calendar with the Service Account email (for subscription portal) with "Make changes and manage sharing" permission

## Subscription Portal — Detailed Requirements

### User Flow
1. Member scans QR code (posted at the club) or navigates to `https://eyc.bjg.pub`
2. Sees a clean, mobile-responsive page with:
   - **Email input field** (required, validated)
   - **Checkboxes** for each calendar:
     - [x] General (Weekly Flyer, Social Events) — checked by default
     - [ ] Kid's (Junior Program & Camps)
     - [ ] Races (Regattas & Racing Schedule)
     - [ ] Harbor (Maintenance & Dock Alerts)
   - **"Subscribe & Sync"** button
3. Backend receives `{ email, selections: ['general', 'races', ...] }`
4. For each selected calendar, calls `calendar.acl.insert` with `role: 'reader'` and `scope: { type: 'user', value: email }`
5. Saves email + selections + timestamp to local database
6. Shows success message with platform-specific help:
   - **Android**: "It's already there! Open your Calendar app and check the sidebar."
   - **iPhone**: "Open Google Calendar app, or sync your Google account in Settings > Calendar > Accounts."

### Backend Logic (Node.js example — adapt for Python if preferred)
```javascript
const CALENDAR_MAP = {
  general: 'eyc_general_id@group.calendar.google.com',
  kids:    'eyc_kids_id@group.calendar.google.com',
  races:   'eyc_races_id@group.calendar.google.com',
  harbor:  'eyc_harbor_id@group.calendar.google.com'
};

app.post('/subscribe', async (req, res) => {
  const { email, selections } = req.body;
  for (const key of selections) {
    await calendar.acl.insert({
      calendarId: CALENDAR_MAP[key],
      requestBody: {
        role: 'reader',
        scope: { type: 'user', value: email },
      },
    });
  }
  saveSubscriber(email, selections);
  res.send("Success!");
});
```

### Subscriber Database Schema
```
email           TEXT PRIMARY KEY
general_sub     BOOLEAN
kids_sub        BOOLEAN
races_sub       BOOLEAN
harbor_sub      BOOLEAN
subscribed_at   TIMESTAMP
last_updated    TIMESTAMP
```

### Google Service Account Setup (for subscription portal)
1. Google Cloud Console → create project → enable Calendar API
2. Create **Service Account** → download `credentials.json` (service account key, NOT OAuth client)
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
- **Post-run dedupe sweep**: Scans ±365 days, groups identical events, keeps the "best" copy (has source URL, longest description), deletes extras.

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

| File                 | Purpose                                                       |
|----------------------|---------------------------------------------------------------|
| `main.py`            | Entry point. Config loading, OAuth, JibeSet scraper, calendar upsert, dedupe sweep. |
| `source_encinal.py`  | Encinal.org scraper. Parses list page HTML, optionally fetches detail pages. |
| `config.yaml`        | All configuration: calendar IDs, scraper URLs, headers, colors, logging. |
| `credentials.json`   | Google OAuth client secret (gitignored). |
| `token.json`         | Cached OAuth token (gitignored, auto-generated). |
| `entrypoint.sh`      | Docker CMD. Runs `main.py` in a loop every 3600s. |
| `Dockerfile`         | Python 3.11-slim, installs deps, copies app. |
| `docker-compose.yml` | Single service `eyc-encinal-sync`, bind-mounts `./` to `/app`. |
| `requirements.txt`   | Python deps: google-api, dateutil, bs4, cloudscraper, etc. |

## Security Rules
- **NEVER commit** `credentials.json` or `token.json` — both are gitignored
- Service account keys for the subscription portal must also be gitignored
- Validate email input server-side before passing to Google API
- Rate-limit the `/subscribe` endpoint to prevent abuse (e.g., 10 requests/minute per IP)

## Timezone
Everything runs in `America/Los_Angeles`. Configured in `config.yaml` under `parsing.timezone` and as `TZ` env var in Docker.

## Development Notes
- The scraper currently uses **OAuth user credentials** (interactive login flow). For the subscription portal, use a **Service Account** instead — no browser flow needed.
- `cloudscraper` is optional but recommended for Encinal.org (their server returns 403 to plain `requests`). Set `use_cloudscraper: true` in config.
- The container bind-mounts the project folder so `token.json`, `run.log`, and other state persist to the host filesystem.
- When adding new event sources, follow the existing pattern: return a list of dicts with keys `summary`, `description`, `location`, `start`, `end`, `url`, `detail_text`, `source_tag`.
