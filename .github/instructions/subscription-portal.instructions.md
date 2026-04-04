---
description: "Use when building or modifying the subscription portal — the web app at eyc.bjg.pub where EYC members subscribe to shared Google Calendars. Covers the frontend form, backend API, Google Calendar ACL integration, subscriber database, and QR code workflow."
applyTo: "**"
---

# Subscription Portal Instructions

## What This Is

A web application served at `https://eyc.bjg.pub` that lets Encinal Yacht Club members subscribe to one or more shared Google Calendars by entering their email address. A QR code posted at the club links here.

## The Four Calendars

| Key      | Name    | Content | Default Checked |
|----------|---------|---------|-----------------|
| general  | General | Weekly Flyer, social events, dinners, club meetings. **No sailing, no races, no classes.** | Yes |
| kids     | Kid's   | Junior program, summer camps, youth sailing classes. | No |
| races    | Races   | Regattas, beer can races, series standings, race committee dates. | No |
| harbor   | Harbor  | Dock maintenance, pump-out status, work parties, harbor master alerts. | No |

## Tech Stack

- **Backend**: Node.js (Express) or Python (FastAPI/Flask) — either is acceptable
- **Frontend**: Single mobile-first HTML page with email input + 4 checkboxes + submit button
- **Auth**: Google Service Account with Calendar API scope
- **Database**: SQLite — stores email, per-calendar subscription booleans, timestamps
- **Google API method**: `calendar.acl.insert` with `role: 'reader'`

## API Contract

### POST /subscribe
```json
{
  "email": "member@example.com",
  "selections": ["general", "races"]
}
```

**Response (200)**:
```json
{
  "status": "ok",
  "subscribed": ["general", "races"]
}
```

**Error (400)**: Invalid email or empty selections
**Error (429)**: Rate limited
**Error (500)**: Google API failure

### GET /subscribers (admin only — protect with API key or basic auth)
Returns list of all subscribers and their calendar selections.

## Implementation Rules

1. **Validate email server-side** — reject malformed addresses before calling Google
2. **Rate-limit `/subscribe`** — max 10 requests/minute per IP to prevent abuse
3. **Idempotent**: If a user is already subscribed to a calendar, `acl.insert` returns a 409 — catch it and treat as success
4. **Save to DB on success only** — don't log a subscription if the Google API call failed
5. **Never expose the service account key** — gitignore it, load from env or mounted secret
6. **QR code should be a dynamic redirect** — point to `eyc.bjg.pub` so the URL can change without reprinting signs

## Google Service Account Setup

1. Google Cloud Console → new project or existing → enable **Google Calendar API**
2. Create a **Service Account** → download JSON key → save as `service-account.json` (gitignored)
3. Copy the service account email (looks like `xxx@project.iam.gserviceaccount.com`)
4. In Google Calendar web → Settings for each of the 4 calendars → Share with specific people → add the service account email → grant **"Make changes and manage sharing"**
5. The service account key is loaded at startup; no interactive OAuth flow needed

## Calendar ID Configuration

Store in environment variables or a config file (NOT hardcoded):
```
GENERAL_CALENDAR_ID=...@group.calendar.google.com
KIDS_CALENDAR_ID=                # NOT YET CREATED — leave empty
RACES_CALENDAR_ID=                # NOT YET CREATED — leave empty
HARBOR_CALENDAR_ID=               # NOT YET CREATED — leave empty
```

**Only the General calendar exists today.** The other 3 are placeholders. The subscription portal must handle missing calendar IDs gracefully:
- Show the checkbox in the UI but mark it as "Coming Soon" (disabled) if the ID is empty
- Skip `acl.insert` for calendars with no configured ID
- Log a warning, don't crash

## Subscriber Database Schema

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

On re-subscription (same email, different selections): UPDATE the row, don't insert a duplicate.

## Frontend UX

- Mobile-first — most users will arrive via QR code on their phone
- EYC yacht club themed (navy blue, white, maybe a burgee logo)
- Single page, no navigation needed
- Success state shows platform-specific instructions:
  - **Android**: "Done! Open your Calendar app — the new calendar(s) appear in the sidebar."
  - **iPhone**: "Open the Google Calendar app. If using Apple Calendar, sync your Google account in Settings > Calendar > Accounts."
- Error state shows a friendly message — never expose raw API errors to the user

## Rate Limits & Gotchas

- Google Calendar sharing invites: ~100–200/day for standard Gmail, higher for Workspace
- `acl.insert` sends an automated invite email from Google — you don't need to send one yourself
- iPhone users may need to visit `calendar.google.com/calendar/syncselect` to toggle shared calendars on
- If a calendar doesn't exist yet (no ID configured), skip it gracefully and log a warning — don't crash
- Currently only General has a calendar ID — Kid's, Races, and Harbor are placeholders awaiting creation
