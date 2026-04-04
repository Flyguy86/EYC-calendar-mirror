# Gmail → Google Calendar (Junior vs General) — Rebuild

This rebuild includes:
- Duplicate detection with content comparison and in-place **updates**
- **Routing**: if the word **"Juniors"** appears in the email (subject/body/sender), send to **Junior’s** calendar, else **General**
- **Logging** to file + console with simple rotation
- **CLI** flags: `--dry-run` and `--query`

## Quick start
1. Create a Google Cloud project, enable **Gmail API** and **Google Calendar API**, create **OAuth client (Desktop)** and download `credentials.json` into this folder.
2. Install deps:
   ```bash
   cd gmail_to_calendar_rebuild
   python -m venv .venv
   source .venv/bin/activate  # Windows: .venv\Scripts\activate
   pip install -r requirements.txt
   ```
3. Edit `config.yaml` — set your `juniors_calendar_id` and `general_calendar_id`.
4. Run a dry run first:
   ```bash
   python main.py --dry-run
   ```
5. If everything looks good:
   ```bash
   python main.py
   ```

## Scheduling
- **Synology**: Task Scheduler → User-defined script → run `python /path/to/main.py` on your schedule.
- **Cron** example (every 10 minutes):
  ```
  */10 * * * * /path/to/gmail_to_calendar_rebuild/.venv/bin/python /path/to/gmail_to_calendar_rebuild/main.py >> /path/to/gmail_to_calendar_rebuild/cron.log 2>&1
  ```

## Notes
- The script labels processed messages (`AutoCalendar/Processed`) and marks them **read**.
- ICS attachments are preferred over free-text parsing when present.
- Duplicate match: same summary (case-insensitive) and start/end within ±5 minutes (searched in a ±15-minute window). If content differs, the event is **patched**.


## New: Create events from Encinal.org (the provided URL)
Run once to scrape and sync:

```bash
python main.py --from-web --dry-run   # preview
python main.py --from-web            # apply
```
# EYC-calendar-mirror
