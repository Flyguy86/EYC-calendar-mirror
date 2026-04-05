#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Fully integrated main.py

Features:
- Robust tz-safe Calendar upsert with all-day vs timed handling
- Source tagging & per-source colors (Encinal/EYC vs JibeSet)
- Encinal events via source_encinal.fetch_events()
- JibeSet "Next Race" scraping with Details-page fetch; title rule: "<Club> — <Regatta>"
  and strip a leading "YYYY -" from the regatta
- Duplicate sweep at end (keeps best copy), detailed logging
- Exponential backoff on Google Calendar API calls
"""

import os
import re
import sys
import yaml
import time
import shutil
import hashlib
import logging
import datetime
from typing import Tuple, Optional, Dict, List
from urllib.parse import urljoin

from dateutil import tz
from dateutil import parser as dtparse

from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from google.auth.exceptions import RefreshError
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

# Optional imports used by the scrapers
try:
    import requests
except Exception:
    requests = None

try:
    import cloudscraper
except Exception:
    cloudscraper = None

try:
    from bs4 import BeautifulSoup
except Exception:
    BeautifulSoup = None

from source_encinal import fetch_events as encinal_fetch  # existing source

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
HERE = os.path.dirname(__file__)
CONFIG_PATH = os.path.join(HERE, "config.yaml")
TOKEN_PATH  = os.path.join(HERE, "token.json")
CRED_PATH   = os.path.join(HERE, "credentials.json")

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
def setup_logging(cfg):
    level_name = (cfg.get("logging", {}).get("level", "INFO") or "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    log_file = cfg.get("logging", {}).get("file", "run.log")
    rotate_mb = int(cfg.get("logging", {}).get("rotate_mb", 5))

    log_path = os.path.join(HERE, log_file)
    if os.path.exists(log_path) and (os.path.getsize(log_path) > rotate_mb * 1024 * 1024):
        ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        shutil.move(log_path, f"{log_path}.{ts}.bak")

    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(log_path, encoding="utf-8"),
                  logging.StreamHandler(sys.stdout)]
    )

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
def load_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}

# ---------------------------------------------------------------------------
# Google OAuth / Calendar
# ---------------------------------------------------------------------------
def get_credentials(scopes):
    logging.info("[main] Ensuring OAuth credentials for scopes: %s", scopes)
    creds = None
    if os.path.exists(TOKEN_PATH):
        creds = Credentials.from_authorized_user_file(TOKEN_PATH, scopes)
    try:
        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                logging.info("[main] Refreshing expired token")
                creds.refresh(Request())
            else:
                if not os.path.exists(CRED_PATH):
                    raise RuntimeError("Missing credentials.json next to main.py")
                logging.info("[main] Launching local OAuth flow")
                flow = InstalledAppFlow.from_client_secrets_file(CRED_PATH, scopes)
                creds = flow.run_local_server(port=0)
            with open(TOKEN_PATH, "w", encoding="utf-8") as token:
                token.write(creds.to_json())
    except RefreshError:
        logging.warning("[main] Token refresh failed, falling back to interactive auth")
        flow = InstalledAppFlow.from_client_secrets_file(CRED_PATH, scopes)
        creds = flow.run_local_server(port=0)
        with open(TOKEN_PATH, "w", encoding="utf-8") as token:
            token.write(creds.to_json())
    return creds

def calendar_service(creds):
    return build("calendar", "v3", credentials=creds, cache_discovery=False)

# Optional: log palette so you can pick colorIds
def maybe_log_color_palette(csvc, cfg):
    if not (cfg.get("colors", {}) or {}).get("log_palette"):
        return
    try:
        colors = csvc.colors().get().execute()
        event_colors = colors.get("event", {})
        logging.info("[colors] Available event colorIds:")
        for cid, meta in sorted(event_colors.items(), key=lambda kv: int(kv[0])):
            logging.info("[colors] id=%s  background=%s  foreground=%s",
                         cid, meta.get("background"), meta.get("foreground"))
    except Exception as e:
        logging.warning("[colors] Failed to fetch color palette: %s", e)

# ---------------------------------------------------------------------------
# Date/Time helpers
# ---------------------------------------------------------------------------
def ensure_aware(dt: datetime.datetime, tzinfo: datetime.tzinfo) -> datetime.datetime:
    """Attach tz if naive; otherwise convert to target tz."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=tzinfo)
    return dt.astimezone(tzinfo)

def parse_event_dt(obj: dict, tzinfo: datetime.tzinfo) -> Optional[datetime.datetime]:
    """
    Google Calendar returns RFC3339:
      - timed: {'dateTime': '2025-09-20T12:34:56-07:00' or '...Z'}
      - all-day: {'date': 'YYYY-MM-DD'} (local date only)
    """
    if "dateTime" in obj and obj.get("dateTime"):
        return dtparse.isoparse(obj["dateTime"]).astimezone(tzinfo)
    if "date" in obj and obj.get("date"):
        d = datetime.date.fromisoformat(obj["date"])
        return datetime.datetime.combine(d, datetime.time.min).replace(tzinfo=tzinfo)
    return None

def within_tolerance(a: datetime.datetime, b: datetime.datetime, minutes: int = 5) -> bool:
    return abs((a - b).total_seconds()) <= minutes * 60

def is_midnight(dt: datetime.datetime) -> bool:
    return dt.time() == datetime.time(0, 0)

def is_all_day_range(start_dt: datetime.datetime, end_dt: datetime.datetime) -> bool:
    # All-day if both at midnight (local tz).
    return is_midnight(start_dt) and is_midnight(end_dt)

def ensure_all_day_end_exclusive(start_dt: datetime.datetime,
                                 end_dt: datetime.datetime) -> Tuple[datetime.datetime, datetime.datetime]:
    """
    Google expects all-day 'end' as EXCLUSIVE date (next day).
    If end <= start, bump to next day.
    """
    if end_dt <= start_dt:
        end_dt = start_dt + datetime.timedelta(days=1)
    return start_dt, end_dt

def dt_to_body_pair(start_dt: datetime.datetime, end_dt: datetime.datetime) -> Tuple[dict, dict]:
    """Return properly typed start/end dicts for Calendar API (both 'date' or both 'dateTime')."""
    if is_all_day_range(start_dt, end_dt):
        start_dt, end_dt = ensure_all_day_end_exclusive(start_dt, end_dt)
        return ({"date": start_dt.date().isoformat()},
                {"date": end_dt.date().isoformat()})
    else:
        return ({"dateTime": start_dt.isoformat()},
                {"dateTime": end_dt.isoformat()})

# ---------------------------------------------------------------------------
# Calendar API helpers (search, diff, upsert) with backoff
# ---------------------------------------------------------------------------
RETRY_STATUSES = {429, 500, 502, 503, 504}

def _with_backoff(callable_execute, *, what: str = "calendar api call"):
    delay = 1.0
    for attempt in range(6):  # ~1+2+4+8+16+32s
        try:
            result = callable_execute()
            if attempt > 0:
                logging.info("[retry] %s succeeded after %d retry(ies)", what, attempt)
            else:
                logging.debug("[retry] %s OK (first try)", what)
            return result
        except HttpError as e:
            status = getattr(getattr(e, "resp", None), "status", None)
            if status in RETRY_STATUSES:
                logging.warning("[retry] %s failed with %s; attempt %d; sleeping %.1fs",
                                what, status, attempt + 1, delay)
                time.sleep(delay)
                delay *= 2
                continue
            raise

def find_existing_event(csvc, calendar_id, start_dt, end_dt, summary, tzinfo, window_minutes=15, source_tag: Optional[str]=None):
    """
    Try to find an existing event near (start,end). First query by summary (fast).
    If not found, fallback search without query to catch retitled items; prefer same sourceTag.
    """
    start_dt = ensure_aware(start_dt, tzinfo)
    end_dt   = ensure_aware(end_dt, tzinfo)
    time_min = (start_dt - datetime.timedelta(minutes=window_minutes)).astimezone(tzinfo).isoformat()
    time_max = (end_dt   + datetime.timedelta(minutes=window_minutes)).astimezone(tzinfo).isoformat()

    def _scan(page_token, with_query: bool):
        args = dict(
            calendarId=calendar_id,
            timeMin=time_min,
            timeMax=time_max,
            singleEvents=True,
            orderBy="startTime",
            pageToken=page_token,
            fields="items(id,summary,start,end,location,description,source,colorId,extendedProperties),nextPageToken"
        )
        if with_query and summary:
            args["q"] = summary
        return _with_backoff(csvc.events().list(**args).execute, what="events.list")

    # Pass 1: with the summary query (fast)
    page_token = None
    candidates = []
    while True:
        res = _scan(page_token, with_query=True)
        candidates.extend(res.get("items", []) or [])
        page_token = res.get("nextPageToken")
        if not page_token:
            break

    key = (summary or "").strip().casefold()
    for ev in candidates:
        ev_summary = (ev.get("summary") or "").strip().casefold()
        ev_start = parse_event_dt(ev.get("start", {}), tzinfo)
        ev_end   = parse_event_dt(ev.get("end",   {}), tzinfo)
        if ev_start and ev_end and ev_summary == key \
           and within_tolerance(start_dt, ev_start) and within_tolerance(end_dt, ev_end):
            return ev

    # Pass 2: fallback without the query (handles retitled items)
    page_token = None
    candidates = []
    while True:
        res = _scan(page_token, with_query=False)
        candidates.extend(res.get("items", []) or [])
        page_token = res.get("nextPageToken")
        if not page_token:
            break

    # Prefer a candidate with matching times; if multiple, prefer same source_tag
    best = None
    for ev in candidates:
        ev_start = parse_event_dt(ev.get("start", {}), tzinfo)
        ev_end   = parse_event_dt(ev.get("end",   {}), tzinfo)
        if not (ev_start and ev_end):
            continue
        if within_tolerance(start_dt, ev_start) and within_tolerance(end_dt, ev_end):
            if source_tag:
                tag = (((ev.get("extendedProperties") or {}).get("private") or {}).get("sourceTag") or "").lower()
                if tag == (source_tag or "").lower():
                    return ev
            best = best or ev
    return best

def _norm(s: Optional[str]) -> str:
    return (s or "").strip()

def _hash_text(s: Optional[str]) -> str:
    return hashlib.md5(_norm(s).encode("utf-8")).hexdigest()

def event_differs(ev, new_fields, tzinfo) -> bool:
    cur_summary     = _norm(ev.get("summary"))
    cur_location    = _norm(ev.get("location"))
    cur_description = _norm(ev.get("description"))
    cur_start       = parse_event_dt(ev.get("start", {}), tzinfo)
    cur_end         = parse_event_dt(ev.get("end",   {}), tzinfo)
    cur_source_url  = ((ev.get("source") or {}).get("url") or "").strip()
    cur_color_id    = _norm(ev.get("colorId"))

    changed = []
    if cur_summary != _norm(new_fields["summary"]): changed.append("summary")
    if cur_location != _norm(new_fields.get("location")): changed.append("location")
    if _hash_text(cur_description) != _hash_text(new_fields.get("description")): changed.append("description")
    if not within_tolerance(cur_start, new_fields["start"], minutes=1): changed.append("start")
    if not within_tolerance(cur_end,   new_fields["end"],   minutes=1): changed.append("end")
    if cur_source_url != (new_fields.get("source_url") or "").strip(): changed.append("source")
    desired_color = _norm(new_fields.get("color_id"))
    if desired_color and cur_color_id != desired_color: changed.append("colorId")

    if changed:
        logging.info("[main] Existing event differs in: %s", ", ".join(changed))
        return True
    return False

def update_calendar_event(csvc, calendar_id, event_id, fields, tzinfo):
    start = ensure_aware(fields["start"], tzinfo)
    end   = ensure_aware(fields["end"],   tzinfo)
    start_body, end_body = dt_to_body_pair(start, end)

    body = {
        "summary": fields["summary"] or "Untitled event",
        "location": fields.get("location") or None,
        "description": fields.get("description") or None,
        "start": start_body,
        "end": end_body,
        "extendedProperties": {"private": {"sourceTag": fields.get("source_tag","") or ""}}
    }
    if fields.get("source_url"):
        body["source"] = {"title": "Event details", "url": fields["source_url"]}
    if fields.get("color_id"):
        body["colorId"] = str(fields["color_id"])

    return _with_backoff(
        csvc.events().patch(calendarId=calendar_id, eventId=event_id, body=body).execute,
        what="events.patch"
    )

def create_calendar_event(csvc, calendar_id, summary, description, location, start_dt, end_dt,
                          source_url=None, tzinfo=None, source_tag: str = "", color_id: Optional[str] = None):
    start = ensure_aware(start_dt, tzinfo) if tzinfo else start_dt
    end   = ensure_aware(end_dt,   tzinfo) if tzinfo else end_dt
    start_body, end_body = dt_to_body_pair(start, end)

    body = {
        "summary": summary or "Untitled event",
        "location": location or None,
        "description": description or None,
        "start": start_body,
        "end": end_body,
        "extendedProperties": {"private": {"sourceTag": source_tag or ""}}
    }
    if source_url:
        body["source"] = {"title": "Event details", "url": source_url}
    if color_id:
        body["colorId"] = str(color_id)

    return _with_backoff(
        csvc.events().insert(calendarId=calendar_id, body=body).execute,
        what="events.insert"
    )

# ---------------------------------------------------------------------------
# Duplicate detection & cleanup
# ---------------------------------------------------------------------------
def _minute_key(dt: datetime.datetime) -> str:
    """Round down to minute and return ISO for grouping."""
    dt = dt.replace(second=0, microsecond=0)
    return dt.isoformat()

def _event_key(ev: dict, tzinfo: datetime.tzinfo) -> Optional[Tuple[str, str, str, str, str]]:
    """
    Build a grouping key for duplicates:
      (summary_lower, kind, start_minute, end_minute, location_lower)
    """
    summary = _norm(ev.get("summary")).casefold()
    start = parse_event_dt(ev.get("start", {}), tzinfo)
    end   = parse_event_dt(ev.get("end",   {}), tzinfo)
    if not start or not end:
        return None
    kind = "date" if is_midnight(start) and is_midnight(end) else "dateTime"
    return (summary, kind, _minute_key(start), _minute_key(end), _norm(ev.get("location")).casefold())

def _event_score(ev: dict) -> Tuple[int, int]:
    """Higher score = better candidate to KEEP."""
    desc_len = len(_norm(ev.get("description")))
    has_source = 1 if ((ev.get("source") or {}).get("url")) else 0
    return (has_source, desc_len)

def dedupe_calendar(csvc, calendar_id: str, tzinfo: datetime.tzinfo,
                    lookback_days: int = 365, lookahead_days: int = 365) -> Dict[str, int]:
    """
    Scan a time window, group duplicates, delete extras.
    Returns dict with stats: {'groups':N,'deleted':M}
    """
    now = datetime.datetime.now(tzinfo)
    time_min = (now - datetime.timedelta(days=lookback_days)).isoformat()
    time_max = (now + datetime.timedelta(days=lookahead_days)).isoformat()

    logging.info("[dedupe] Scanning calendar=%s window=%s → %s",
                 calendar_id, time_min, time_max)

    # Fetch all events in window
    page_token = None
    items: List[dict] = []
    while True:
        res = _with_backoff(
            csvc.events().list(
                calendarId=calendar_id,
                timeMin=time_min,
                timeMax=time_max,
                singleEvents=True,
                orderBy="startTime",
                pageToken=page_token,
                fields="items(id,summary,start,end,location,description,source,colorId,extendedProperties,created,updated),nextPageToken"
            ).execute,
            what="events.list(dedupe)"
        )
        batch = res.get("items", []) or []
        items.extend(batch)
        page_token = res.get("nextPageToken")
        if not page_token:
            break

    # Group by duplicate key
    groups: Dict[Tuple[str, str, str, str, str], List[dict]] = {}
    for ev in items:
        key = _event_key(ev, tzinfo)
        if not key:
            continue
        groups.setdefault(key, []).append(ev)

    deleted = 0
    groups_with_dupes = 0

    for key, evs in groups.items():
        if len(evs) <= 1:
            continue

        groups_with_dupes += 1
        # Choose best to keep
        evs_sorted = sorted(
            evs,
            key=lambda e: _event_score(e),
            reverse=True
        )
        keep = evs_sorted[0]
        to_delete = evs_sorted[1:]

        k_summary, k_kind, k_start, k_end, k_loc = key
        logging.info("[dedupe] Group detected (%d items): summary=%r kind=%s start=%s end=%s loc=%r",
                     len(evs), k_summary, k_kind, k_start, k_end, k_loc)

        for extra in to_delete:
            ev_id = extra.get("id")
            try:
                _with_backoff(
                    csvc.events().delete(calendarId=calendar_id, eventId=ev_id).execute,
                    what="events.delete"
                )
                logging.info("[dedupe] Deleted duplicate id=%s (kept id=%s)", ev_id, keep.get("id"))
                deleted += 1
            except HttpError as e:
                logging.error("[dedupe] Failed to delete id=%s: %s", ev_id, e)

    logging.info("[dedupe] Done. Groups with dupes=%d, Deleted=%d", groups_with_dupes, deleted)
    return {"groups": groups_with_dupes, "deleted": deleted}

# ---------------------------------------------------------------------------
# Routing, colors & description composition
# ---------------------------------------------------------------------------
def route_calendar(subject: str, sender: str, body: str, calendars_cfg):
    text = f"{subject}\n{sender}\n{body}".lower()
    return calendars_cfg["juniors_calendar_id"] if "juniors" in text else calendars_cfg["general_calendar_id"]

def _compose_description(base_desc: str, url: str, detail_text: str) -> str:
    parts = []
    if base_desc:
        parts.append(base_desc.strip())
    if url:
        parts.append(f"More details: {url}")
    if detail_text:
        parts.append(detail_text.strip())
    desc = "\n\n".join(parts)
    # Keep well under Calendar limits; add marker if truncated.
    if len(desc) > 8192:
        return desc[:8150] + "\n\n[truncated]"
    return desc

def color_for_source(source_tag: str, cfg) -> Optional[str]:
    """
    Returns a string colorId (e.g. '11') or None.
    Configure in config.yaml:
      colors:
        encinal_color_id: "7"
        jibeset_color_id: "11"
        log_palette: false
    """
    colors_cfg = cfg.get("colors", {}) or {}
    if (source_tag or "").lower() in ("jibeset",):
        return str(colors_cfg.get("jibeset_color_id") or "").strip() or None
    # default to encinal/EYC color
    return (str(colors_cfg.get("encinal_color_id") or colors_cfg.get("eyc_color_id") or "").strip() or None)

# ---------------------------------------------------------------------------
# JibeSet: fetch & parse (with title rule "<Club> — <Regatta>" and strip "YYYY -")
# ---------------------------------------------------------------------------
YEAR_PREFIX_RE = re.compile(r'^\s*(?:19|20)\d{2}\s*[-–—:]\s*', re.I)

def strip_year_prefix(s: str) -> str:
    """Remove a leading 'YYYY -' style prefix."""
    return YEAR_PREFIX_RE.sub('', (s or '')).strip()

def extract_club_and_regatta(cells: List[str]) -> Tuple[str, str]:
    """
    Guess Club and Regatta from a JibeSet row:
      - Club: text containing YC / Yacht Club / common acronyms
      - Regatta: cell mentioning Regatta/Series/Race/etc., else the longest non-empty cell
    Then strip leading 'YYYY - ' from the regatta, and avoid duplicating club in regatta.
    """
    club = ''
    regatta = ''

    for s in cells:
        if re.search(r'\b(?:YC|Yacht\s*Club|Sailing\s*Club|Boat\s*Club|StFYC|SFYC|EYC|BYC|RYC|GGYC|SBYC|TYC|HMBYC|Encinal\s*YC|Berkeley\s*YC|Richmond\s*YC)\b', s, re.I):
            club = s.strip()
            break

    reg_cands = [s for s in cells if re.search(r'\b(Regatta|Series|Race|Cup|Classic|Championship|Midwinters|Beer\s*Can|Wednesday\s*Night)\b', s, re.I)]
    if reg_cands:
        regatta = max(reg_cands, key=len).strip()
    else:
        non_empty = [s for s in cells if s.strip()]
        regatta = (max(non_empty, key=len).strip() if non_empty else '')

    regatta = strip_year_prefix(regatta)

    if club and regatta and club.lower() in regatta.lower():
        regatta = re.sub(re.escape(club), '', regatta, flags=re.I).strip(' -–—:|')

    regatta = re.sub(r'\s{2,}', ' ', regatta).strip(' -–—:')
    club    = re.sub(r'\s{2,}', ' ', club).strip(' -–—:')

    return club, regatta

def _get_session(use_cloudscraper: bool, headers: dict):
    if use_cloudscraper and cloudscraper is not None:
        s = cloudscraper.create_scraper()
    else:
        if requests is None:
            raise RuntimeError("requests module not available")
        s = requests.Session()
    default_headers = {
        "User-Agent": headers.get("User-Agent") or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                                                   "Chrome/120.0 Safari/537.36"
    }
    s.headers.update({**default_headers, **(headers or {})})
    return s

def _soup(html: str) -> "BeautifulSoup":
    if BeautifulSoup is None:
        raise RuntimeError("bs4 (BeautifulSoup) not installed")
    return BeautifulSoup(html, "html.parser")

def _text(el) -> str:
    return " ".join((el.get_text(" ", strip=True) if el else "").
                    replace("\xa0", " ").split())

def _extract_detail_text(session, url: str, timeout: int) -> str:
    try:
        r = session.get(url, timeout=timeout)
        r.raise_for_status()
        soup = _soup(r.text)
        sel = (soup.select_one("#content") or soup.select_one(".content") or
               soup.select_one("main") or soup.select_one("body"))
        return _text(sel)
    except Exception as e:
        logging.warning("[jibeset] Failed to fetch detail page %s: %s", url, e)
        return ""

def _parse_dt_guess(s: str, tzinfo: datetime.tzinfo) -> Tuple[datetime.datetime, bool]:
    if not s:
        raise ValueError("empty date string")
    has_time = any(tok in s.lower() for tok in ["am", "pm", ":"])
    dt = dtparse.parse(s, fuzzy=True, dayfirst=False)
    if not has_time:
        dt = datetime.datetime.combine(dt.date(), datetime.time.min)
        return dt.replace(tzinfo=tzinfo), True
    return ensure_aware(dt, tzinfo), False

def fetch_jibeset_events(*,
                         tzname: str,
                         url: str = "https://jibeset.net/nextrace.php",
                         headers: dict = None,
                         use_cloudscraper: bool = False,
                         input_html: str = "",
                         follow_detail: bool = True,
                         detail_timeout_sec: int = 20) -> List[dict]:
    tzinfo = tz.gettz(tzname)
    headers = headers or {}

    if input_html:
        with open(input_html, "r", encoding="utf-8") as f:
            html = f.read()
        base_url = url
        session = _get_session(use_cloudscraper, headers)  # for details
    else:
        session = _get_session(use_cloudscraper, headers)
        base_url = url
        resp = session.get(url, timeout=detail_timeout_sec)
        resp.raise_for_status()
        html = resp.text

    soup = _soup(html)

    # Identify the most plausible race table by header keywords and row count
    tables = soup.find_all("table")
    target_table = None
    for t in tables:
        hdr_text = _text(t.find("tr"))[:200].lower()
        if any(k in hdr_text for k in ["date", "time", "race", "event", "regatta", "series"]):
            rows = t.find_all("tr")
            if len(rows) >= 3:
                target_table = t if (target_table is None or len(rows) > len(target_table.find_all("tr"))) else target_table
    if target_table is None:
        target_table = soup  # fallback: scan all rows

    events: List[dict] = []
    rows = target_table.find_all("tr")
    for tr in rows:
        tds = tr.find_all("td")
        if len(tds) < 2:
            continue

        cells_text = [_text(td) for td in tds]
        row_text = " | ".join(cells_text)

        # Details link
        details_a = None
        for a in tr.find_all("a"):
            atxt = (a.get_text(" ", strip=True) or "").lower()
            href = (a.get("href") or "").lower()
            if "detail" in atxt or "detail" in href:
                details_a = a
                break
        detail_url = urljoin(base_url, details_a.get("href")) if details_a and details_a.get("href") else ""

        # ---- Summary per rule: "<Club> — <Regatta>", strip "YYYY -"
        club_name, regatta_name = extract_club_and_regatta(cells_text)
        if club_name or regatta_name:
            summary_guess = f"{club_name} — {regatta_name}".strip(' —')
        else:
            # Fallback: previous heuristic (longest cell, else link text)
            sorted_cells = sorted(cells_text, key=lambda s: len(s), reverse=True)
            summary_guess = (sorted_cells[0] if sorted_cells else "").strip()
            if not summary_guess:
                title_link = tr.find("a")
                summary_guess = (title_link.get_text(" ", strip=True) if title_link else "").strip()

        # Date/Time
        date_cell = cells_text[0] if cells_text else row_text
        try:
            start_dt, all_day = _parse_dt_guess(date_cell, tzinfo)
        except Exception:
            try:
                start_dt, all_day = _parse_dt_guess(row_text, tzinfo)
            except Exception as e:
                logging.debug("[jibeset] Could not parse date in row %r: %s", row_text, e)
                continue

        # End time heuristic
        end_dt = start_dt
        time_cell = ""
        for s in cells_text:
            if "-" in s and any(x in s.lower() for x in ["am", "pm", ":"]):
                time_cell = s
                break
        if time_cell:
            try:
                part = time_cell.split("-")[-1]
                dt_end = dtparse.parse(part, fuzzy=True, default=start_dt)
                end_dt = ensure_aware(dt_end, tzinfo)
            except Exception:
                pass
        if end_dt == start_dt:
            end_dt = (start_dt + datetime.timedelta(days=1)) if all_day else (start_dt + datetime.timedelta(hours=2))

        # Location heuristic
        location = ""
        for s in cells_text:
            if any(tok in s.lower() for tok in [
                "yc", "yacht", "harbor", "harbour", "marina", "club",
                "berkeley", "alameda", "oakland", "sf", "san francisco", "richmond"
            ]):
                location = s
                break

        # Detail page text
        detail_text = ""
        if detail_url and follow_detail:
            try:
                detail_text = _extract_detail_text(session, detail_url, detail_timeout_sec)
            except Exception as e:
                logging.debug("[jibeset] detail fetch failed: %s", e)

        # Base description: row text for context
        base_desc = row_text

        events.append({
            "summary": summary_guess or "Regatta / Race",
            "description": base_desc,
            "location": location,
            "start": start_dt,
            "end": end_dt,
            "url": detail_url or url,
            "detail_text": detail_text,
            "source_tag": "jibeset"
        })

    logging.info("[jibeset] Parsed %d event(s) from %s", len(events), url)
    return events

# ---------------------------------------------------------------------------
# Cycle counter (persists across container restarts via bind-mount)
# ---------------------------------------------------------------------------
_CYCLE_COUNTER_FILE = os.path.join(HERE, ".cycle_counter")

def _next_cycle_number() -> int:
    """Read, increment, and write the cycle counter file. Returns the new count."""
    try:
        with open(_CYCLE_COUNTER_FILE, "r", encoding="utf-8") as f:
            cycle = int(f.read().strip())
    except Exception:
        cycle = 0
    cycle += 1
    try:
        with open(_CYCLE_COUNTER_FILE, "w", encoding="utf-8") as f:
            f.write(str(cycle))
    except Exception as exc:
        logging.debug("[main] Could not write cycle counter: %s", exc)
    return cycle

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    cfg = load_config()
    setup_logging(cfg)

    cycle_num = _next_cycle_number()
    run_start = time.time()
    logging.info("[main] ===== CYCLE-START #%d =====", cycle_num)

    tzname = cfg.get("parsing", {}).get("timezone", "UTC")
    tzinfo = tz.gettz(tzname)
    logging.info("[main] Timezone: %s", tzname)

    creds = get_credentials(cfg["google"]["scopes"])
    cal = calendar_service(creds)
    maybe_log_color_palette(cal, cfg)

    # ---------------- Encinal / EYC ----------------
    enc_cfg = cfg.get("encinal", {}) or {}
    e_url = enc_cfg.get("url")
    e_use_cloud = bool(enc_cfg.get("use_cloudscraper", False))
    e_headers = enc_cfg.get("headers", {}) or {}
    e_input_html = enc_cfg.get("input_html", "") or ""
    e_follow_detail = bool(enc_cfg.get("follow_detail", True))
    e_detail_timeout_sec = int(enc_cfg.get("detail_timeout_sec", 25))

    logging.info("[main] Step 1A: Fetch Encinal events (detail=%s, cloudscraper=%s, offline=%s)",
                 e_follow_detail, e_use_cloud, bool(e_input_html))
    t1a = time.time()
    all_events: List[dict] = []
    enc_events: List[dict] = []   # pre-init so Step 2 log line is safe if fetch fails
    try:
        enc_events = encinal_fetch(
            tzname=tzname,
            url=e_url,
            headers=e_headers,
            use_cloudscraper=e_use_cloud,
            input_html=e_input_html,
            follow_detail=e_follow_detail,
            detail_timeout_sec=e_detail_timeout_sec
        )
        all_events.extend(enc_events)
        logging.info("[main] Step 1A complete: %.1fs — %d Encinal event(s)", time.time() - t1a, len(enc_events))
    except Exception as e:
        logging.error("[main] Encinal fetch failed (%.1fs): %s", time.time() - t1a, e)

    # ---------------- JibeSet ----------------
    js_cfg = cfg.get("jibeset", {}) or {}
    j_url = js_cfg.get("url", "https://jibeset.net/nextrace.php")
    j_use_cloud = bool(js_cfg.get("use_cloudscraper", False))
    j_headers = js_cfg.get("headers", {}) or {}
    j_input_html = js_cfg.get("input_html", "") or ""
    j_follow_detail = bool(js_cfg.get("follow_detail", True))
    j_detail_timeout_sec = int(js_cfg.get("detail_timeout_sec", 20))

    logging.info("[main] Step 1B: Fetch JibeSet events (detail=%s, cloudscraper=%s, offline=%s)",
                 j_follow_detail, j_use_cloud, bool(j_input_html))
    t1b = time.time()
    jibe_events: List[dict] = []  # pre-init so Step 2 log line is safe if fetch fails
    try:
        jibe_events = fetch_jibeset_events(
            tzname=tzname,
            url=j_url,
            headers=j_headers,
            use_cloudscraper=j_use_cloud,
            input_html=j_input_html,
            follow_detail=j_follow_detail,
            detail_timeout_sec=j_detail_timeout_sec
        )
        all_events.extend(jibe_events)
        logging.info("[main] Step 1B complete: %.1fs — %d JibeSet event(s)", time.time() - t1b, len(jibe_events))
    except Exception as e:
        logging.error("[main] JibeSet fetch failed (%.1fs): %s", time.time() - t1b, e)

    # ---------------- Upsert to Calendar ----------------
    logging.info("[main] Step 2: Upsert %d event(s) into Google Calendar "
                 "(encinal=%d, jibeset=%d)",
                 len(all_events), len(enc_events), len(jibe_events))
    t2 = time.time()
    created = updated = skipped = 0

    for ev in all_events:
        summary     = ev.get("summary", "") or ""
        base_desc   = ev.get("description", "") or ""
        ev_url      = ev.get("url", "") or ""
        detail_text = ev.get("detail_text", "") or ""
        location    = ev.get("location", "") or ""
        source_tag  = (ev.get("source_tag") or "encinal").lower()

        # Enrich description with URL + detail page content
        final_desc = _compose_description(base_desc, ev_url, detail_text)

        cal_id = route_calendar(summary, "", final_desc, cfg["calendars"])

        try:
            candidate = {
                "summary": summary,
                "description": final_desc,
                "location": location,
                "start": ensure_aware(ev["start"], tzinfo),
                "end": ensure_aware(ev["end"], tzinfo),
                "source_url": ev_url,
                "source_tag": source_tag,
                "color_id": color_for_source(source_tag, cfg)
            }

            dbg_type = lambda dt: "date" if is_midnight(dt) else "dateTime"
            logging.debug("[main] Typing for '%s': start=%s end=%s color=%s source=%s",
                          summary, dbg_type(candidate["start"]), dbg_type(candidate["end"]),
                          candidate["color_id"], source_tag)

            existing = find_existing_event(
                cal, cal_id, candidate["start"], candidate["end"], candidate["summary"], tzinfo, source_tag=source_tag
            )
            if existing:
                if event_differs(existing, candidate, tzinfo):
                    update_calendar_event(cal, cal_id, existing["id"], candidate, tzinfo)
                    logging.info("[main] Updated: %s (%s)", summary, existing.get("id"))
                    updated += 1
                else:
                    logging.info("[main] No change: %s (%s)", existing.get("summary"), existing.get("id"))
                    skipped += 1
            else:
                created_ev = create_calendar_event(
                    cal, cal_id,
                    candidate["summary"], candidate["description"], candidate["location"],
                    candidate["start"], candidate["end"],
                    candidate.get("source_url"),
                    tzinfo=tzinfo,
                    source_tag=source_tag,
                    color_id=candidate.get("color_id")
                )
                logging.info("[main] Created: %s (%s)", created_ev.get("summary"), created_ev.get("id"))
                created += 1

        except HttpError as e:
            logging.error("[main] Calendar API error on %r: %s", summary, e)

    logging.info("[main] Step 2 complete: %.1fs — Created %d, Updated %d, Skipped %d.",
                 time.time() - t2, created, updated, skipped)

    # ---------------- Post-run dedupe sweep ----------------
    cal_ids = set()
    cals_cfg = cfg.get("calendars", {}) or {}
    for key in ("general_calendar_id", "juniors_calendar_id",
                "races_calendar_id", "harbor_calendar_id"):
        cid = cals_cfg.get(key)
        if cid:
            cal_ids.add(cid)

    t3 = time.time()
    for cid in cal_ids:
        stats = dedupe_calendar(cal, cid, tzinfo, lookback_days=365, lookahead_days=365)
        logging.info("[main] Dedupe stats for %s: %s", cid, stats)
    logging.info("[main] Step 3 (Dedupe) complete: %.1fs — %d calendar(s) scanned",
                 time.time() - t3, len(cal_ids))

    logging.info("[main] ===== CYCLE-END #%d: total %.1fs =====", cycle_num, time.time() - run_start)

if __name__ == "__main__":
    main()
