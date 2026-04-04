---
description: "Use when modifying the scraper/sync service — the Python process that scrapes Encinal.org and JibeSet.net and upserts events into Google Calendar. Covers source parsing, upsert logic, dedup sweep, color coding, routing, and Docker deployment."
applyTo: "main.py,source_encinal.py,config.yaml,Dockerfile,docker-compose.yml,entrypoint.sh,requirements.txt"
---

# Scraper/Sync Service Instructions

## What This Is

A Python 3.11 service that runs hourly in Docker. It scrapes event data from two web sources (Encinal.org and JibeSet.net), then upserts the events into Google Calendar with duplicate detection, diff-and-patch updates, color coding, and a post-run dedupe sweep.

## Event Sources

### Encinal.org (`source_encinal.py`)
- Parses the .NET CMS calendar list page
- Extracts: date headers (`"Wednesday, April 9, 2026"`), time ranges (`"6:00 PM - 9:00 PM"`), event titles (from anchor tags), and descriptions
- Optionally follows detail-page links for richer description text
- Source tag: `encinal`
- Anti-bot: uses `cloudscraper` when `use_cloudscraper: true` in config; also warms up with a root-page GET first
- Default location: `"Encinal Yacht Club, Alameda, CA"`

### JibeSet.net (inline in `main.py`)
- Parses the "Next Race" HTML table at `https://jibeset.net/nextrace.php`
- Title format: `"<Club> — <Regatta>"` — strips leading `"YYYY -"` from regatta names
- Identifies clubs via regex for known abbreviations (YC, EYC, BYC, StFYC, etc.)
- Source tag: `jibeset`

### Adding New Sources
Return a list of dicts with these keys:
```python
{
    "summary": str,       # event title (max 200 chars)
    "description": str,   # plain-text description
    "location": str,      # venue/address
    "start": datetime,    # timezone-aware
    "end": datetime,      # timezone-aware
    "url": str,           # link to event detail page
    "detail_text": str,   # scraped detail page content (optional)
    "source_tag": str     # identifier for color coding
}
```

## Upsert Logic

### Duplicate Detection
Two-pass search in a ±15-minute window around the event's start/end:
1. **Pass 1**: Query Google Calendar with matching summary text (fast)
2. **Pass 2**: Fallback scan without summary filter (catches retitled events)

Match criteria: summary (case-insensitive) + start/end within ±5 minutes.
Prefers events with matching `sourceTag` in extended properties.

### Diff & Patch
If an existing event matches but content differs (summary, location, description, times, source URL, or color), it's patched in-place via `events.patch`. No deletions, no duplicate creation.

### Post-Run Dedupe Sweep
After all upserts, scans each calendar ±365 days:
- Groups events by (summary, kind, start_minute, end_minute, location)
- Keeps the "best" copy: prefers events with a source URL, then longest description
- Deletes extras

## Routing (Current — needs expansion)

The `route_calendar()` function currently routes to:
- `juniors_calendar_id` if `"juniors"` appears in event text
- `general_calendar_id` otherwise

**When adding the 4-calendar structure**, expand routing to sort events into General, Kid's, Races, and Harbor based on keywords and source tags. JibeSet events should route to Races.

## Color Coding

Configured in `config.yaml` under `colors:`:
```yaml
colors:
  encinal_color_id: "7"    # peacock/teal
  jibeset_color_id: "11"   # tomato/red
  log_palette: false        # set true to dump all colorIds to log
```

## Retry / Backoff

All Google Calendar API calls go through `_with_backoff()`:
- Retries on HTTP 429, 500, 502, 503, 504
- Exponential backoff: 1s, 2s, 4s, 8s, 16s, 32s (6 attempts, ~63s total)
- Non-retryable errors raise immediately

## Docker Deployment

```bash
docker compose up -d          # start
docker compose down            # stop
docker compose logs -f         # tail logs
docker compose up -d --build   # rebuild after code changes
```

The container bind-mounts `./` to `/app`, so `token.json`, `run.log`, and config changes persist to the host.

## Config Reference (`config.yaml`)

| Section | Key | Purpose |
|---------|-----|---------|
| `google.scopes` | OAuth scopes | Always `https://www.googleapis.com/auth/calendar` |
| `calendars.*_calendar_id` | Calendar IDs | Google Calendar `@group.calendar.google.com` IDs |
| `parsing.timezone` | Timezone | `America/Los_Angeles` |
| `encinal.url` | Scraper URL | The .NET CMS calendar list page |
| `encinal.use_cloudscraper` | Anti-bot | `true` recommended (Encinal.org returns 403 to plain requests) |
| `encinal.follow_detail` | Detail pages | `true` to enrich events with detail page content |
| `encinal.input_html` | Offline mode | Path to saved HTML file for testing without hitting the server |
| `jibeset.url` | JibeSet URL | `https://jibeset.net/nextrace.php` |
| `colors.*_color_id` | Event colors | Google Calendar colorId strings |
| `logging.level` | Log level | DEBUG, INFO, WARNING, ERROR |

## Security

- **NEVER commit** `credentials.json` or `token.json` — both are in `.gitignore`
- OAuth token auto-refreshes; if refresh fails, falls back to interactive auth (requires browser access from the container — won't work headless)
