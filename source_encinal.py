import re, datetime, logging, time, os
from typing import Optional, Tuple, List, Dict
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from dateutil import tz
import requests

try:
    import cloudscraper  # optional
except Exception:
    cloudscraper = None

DEFAULT_LIST_URL = "https://www.encinal.org/default.aspx?p=.NET_Calendar&noReset=yes&mtab=true&ssid=&qfilter=&startdate=&title=Calendar+of+Events&subtitle=&showfilter=&chgs=&view=l5"

def _clean_text(s: str) -> str:
    return re.sub(r'\s+', ' ', (s or '').strip())

def _session_like_browser(headers: dict, use_cloudscraper: bool):
    if use_cloudscraper and cloudscraper is not None:
        s = cloudscraper.create_scraper(browser={'browser': 'chrome', 'platform': 'windows', 'mobile': False})
    else:
        s = requests.Session()
    if headers:
        s.headers.update(headers)
    return s

def _warmup(sess, url: str):
    try:
        r0 = sess.get("https://www.encinal.org/", timeout=20)
        logging.info("[encinal] Warm-up GET site root -> %s", r0.status_code)
    except Exception as e:
        logging.debug("[encinal] Warm-up failed (ok): %s", e)

def _fetch_html(sess, url: str, max_attempts=3) -> str:
    backoff = 1.0
    for attempt in range(1, max_attempts+1):
        r = None
        try:
            r = sess.get(url, timeout=30)
            logging.info("[encinal] GET %s -> %s (attempt %d/%d)", url, r.status_code, attempt, max_attempts)
            if r.status_code == 200:
                return r.text
            if r.status_code in (403, 429, 503):
                time.sleep(backoff); backoff *= 2
                continue
            r.raise_for_status()
        except requests.HTTPError:
            if r is not None and r.status_code in (403, 429, 503):
                time.sleep(backoff); backoff *= 2
                continue
            raise
        except Exception as e:
            logging.warning("[encinal] Request error (attempt %d): %s", attempt, e)
            time.sleep(backoff); backoff *= 2
    raise requests.HTTPError(f"Failed to fetch {url} after retries")

def _iter_text_nodes(body):
    for el in body.find_all(string=True):
        t = _clean_text(el)
        if t:
            yield el, t

def _extract_anchor_url_from_title_node(node) -> Optional[str]:
    """Find the nearest anchor for the title node."""
    if node.parent and node.parent.name == "a" and node.parent.get("href"):
        return node.parent["href"]
    # or search upwards for the nearest <a>
    parent = node.parent
    for _ in range(3):  # climb a few levels just in case
        if not parent: break
        a = parent.find("a", href=True)
        if a and a.get_text(strip=True):
            return a["href"]
        parent = parent.parent
    return None

def parse_encinal_html(html: str, tzname: str, base_url: str) -> List[dict]:
    soup = BeautifulSoup(html, "html.parser")
    tzinfo = tz.gettz(tzname)

    events: List[Dict] = []
    current_date = None

    date_pat = re.compile(r'^[A-Za-z]+,\s+[A-Za-z]+\s+\d{1,2},\s+\d{4}$')
    time_range_pat = re.compile(r'^\s*(\d{1,2}:\d{2}\s*[AP]M)\s*-\s*(\d{1,2}:\d{2}\s*[AP]M)\s*$')
    time_single_pat = re.compile(r'^\s*(\d{1,2}:\d{2}\s*[AP]M)\s*$')

    body = soup.find("body")
    if not body:
        logging.warning("[encinal] No <body> found in page; returning 0 events.")
        return events

    last_time = None
    last_title = None
    last_url = None
    expect_description = False

    for node, textval in _iter_text_nodes(body):
        # Date header
        if date_pat.match(textval):
            current_date = textval
            logging.debug("[encinal] Date header: %s", current_date)
            last_time = last_title = last_url = None
            expect_description = False
            continue

        # Time
        mrange = time_range_pat.match(textval)
        msingle = time_single_pat.match(textval) if not mrange else None
        if mrange or msingle:
            last_time = textval
            logging.debug("[encinal] Time: %s under %s", last_time, current_date)
            last_title = last_url = None
            expect_description = False
            continue

        # Title (likely anchor)
        if last_time and not last_title:
            if node.parent and (node.parent.name == "a" or node.parent.find("a")):
                last_title = textval
                href = _extract_anchor_url_from_title_node(node)
                last_url = urljoin(base_url, href) if href else None
                logging.debug("[encinal] Title: %s | URL: %s", last_title, last_url)
                expect_description = True
                continue

        # Description
        if last_time and last_title and expect_description:
            description = textval
            if not current_date:
                logging.warning("[encinal] Skip (no date header) title=%r", last_title)
                last_time = last_title = last_url = None
                expect_description = False
                continue

            try:
                dt_base = datetime.datetime.strptime(current_date, "%A, %B %d, %Y").date()
            except ValueError:
                logging.warning("[encinal] Bad date header: %r", current_date)
                last_time = last_title = last_url = None
                expect_description = False
                continue

            mrange = time_range_pat.match(last_time)
            msingle = time_single_pat.match(last_time) if not mrange else None
            if mrange:
                t1 = datetime.datetime.strptime(mrange.group(1), "%I:%M %p").time()
                t2 = datetime.datetime.strptime(mrange.group(2), "%I:%M %p").time()
                start_dt = datetime.datetime.combine(dt_base, t1).replace(tzinfo=tzinfo)
                end_dt = datetime.datetime.combine(dt_base, t2).replace(tzinfo=tzinfo)
            elif msingle:
                t1 = datetime.datetime.strptime(msingle.group(1), "%I:%M %p").time()
                start_dt = datetime.datetime.combine(dt_base, t1).replace(tzinfo=tzinfo)
                end_dt = start_dt + datetime.timedelta(hours=1)
            else:
                start_dt = datetime.datetime.combine(dt_base, datetime.time.min).replace(tzinfo=tzinfo)
                end_dt = start_dt + datetime.timedelta(hours=1)

            event = {
                "summary": last_title[:200],
                "description": description,
                "location": "Encinal Yacht Club, Alameda, CA",
                "start": start_dt,
                "end": end_dt,
                "url": last_url,              # <— include URL we plan to follow
                "detail_text": "",            # filled later if follow_detail
                "source_tag": "encinal",
            }
            events.append(event)
            logging.info("[encinal] Event parsed: %s | %s → %s | URL=%s",
                         event["summary"], event["start"].isoformat(), event["end"].isoformat(), event["url"])

            last_time = last_title = last_url = None
            expect_description = False

    logging.info("[encinal] Parse complete. Total events: %d", len(events))
    return events

def _scrape_detail(sess, url: str, timeout_sec: int) -> str:
    """Fetch an individual event page and return a nice text summary."""
    if not url:
        return ""
    try:
        r = sess.get(url, timeout=timeout_sec)
        logging.info("[encinal] Detail GET %s -> %s", url, r.status_code)
        r.raise_for_status()
    except Exception as e:
        logging.warning("[encinal] Detail fetch failed for %s: %s", url, e)
        return ""

    soup = BeautifulSoup(r.text, "html.parser")

    # Heuristic: prioritize main content containers commonly used by .NET club CMSs
    candidates = []
    for sel in [
        "#MainContent", ".MainContent", "#content", ".content", "#main", ".main",
        ".event-detail", ".moduleContent", ".module-content", ".container"
    ]:
        block = soup.select_one(sel)
        if block:
            candidates.append(block)

    text_blocks = []
    if candidates:
        for c in candidates[:3]:
            t = _clean_text(c.get_text(separator="\n"))
            if t and t not in text_blocks:
                text_blocks.append(t)
    else:
        # fallback: whole body
        body = soup.find("body")
        if body:
            text_blocks.append(_clean_text(body.get_text(separator="\n")))

    detail_text = "\n\n".join(filter(None, text_blocks))
    # Trim very long pages
    if len(detail_text) > 4000:
        detail_text = detail_text[:4000] + " … (truncated)"
    return detail_text

def fetch_events(tzname="America/Los_Angeles",
                 url: Optional[str] = None,
                 headers: Optional[dict] = None,
                 use_cloudscraper: bool = False,
                 input_html: str = "",
                 follow_detail: bool = True,
                 detail_timeout_sec: int = 25) -> List[dict]:
    """
    Public entry: fetch or load HTML, parse list, optionally fetch detail pages.
    """
    base_url = "https://www.encinal.org/"
    headers = headers or {}

    # Build session (requests or cloudscraper)
    sess = _session_like_browser(headers, use_cloudscraper)
    _warmup(sess, base_url)

    # Get list HTML (either from file or from web)
    if input_html:
        logging.info("[encinal] Loading HTML from file: %s", input_html)
        with open(input_html, "r", encoding="utf-8", errors="ignore") as f:
            html = f.read()
    else:
        target_url = url or DEFAULT_LIST_URL
        logging.info("[encinal] Fetching URL: %s (cloudscraper=%s)", target_url, bool(cloudscraper and use_cloudscraper))
        html = _fetch_html(sess, target_url)

    # Parse list
    events = parse_encinal_html(html, tzname, base_url)

    # Follow detail pages (optional)
    if follow_detail:
        logging.info("[encinal] Following detail links for %d event(s)…", len(events))
        for ev in events:
            if not ev.get("url"):
                logging.debug("[encinal] (no detail URL) %s", ev.get("summary"))
                continue
            ev["detail_text"] = _scrape_detail(sess, ev["url"], detail_timeout_sec)
            if ev["detail_text"]:
                logging.info("[encinal] Detail scraped for %s (%d chars)", ev["summary"], len(ev["detail_text"]))
            else:
                logging.info("[encinal] No detail content for %s", ev["summary"])

    return events
