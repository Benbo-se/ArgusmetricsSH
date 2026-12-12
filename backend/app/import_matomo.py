"""Bring a website's history over from Matomo (#53).

"You lose five years of statistics" is what stops a switch, however good the
new tool is. This reads Matomo's own visit log through its Reporting API and
writes each pageview in it as a pageview here, so every card, filter, funnel,
export and query on the dashboard works on the imported years as it does on
today. Nothing is aggregated on the way and nothing has to be merged later.

    ./argus import-matomo --website 14 --matomo-url https://stats.example.org \\
                          --site-id 3 --from 2021-01-01 --to 2026-12-12

The token is asked for, never taken as an argument where it would land in
the shell history, or read from MATOMO_TOKEN. It needs view access to the
site in Matomo and is used for nothing else.

What comes over, per visit, for each page it viewed: the page and hostname,
the time, the referrer (the visit's own for its first page, the page before
for the rest, as a browser would send it), country, device type, browser and
system with their major versions, language, screen width and campaign tags.
Not the address, not Matomo's visitor id: a visitor here is the daily hash,
made from Matomo's visitor id, the day and this instance's secret, so one
person on one day is one visitor and nothing follows them across days, as
for traffic recorded here.

What does not come over: events, goals, downloads, outlinks and orders, which
Matomo defines in ways that do not map one to one. A Matomo instance that has
deleted its raw logs (the "delete old raw data" setting) has only reports
left for those days, and those cannot become pageviews: the days come over
empty, and the summary says how many.

A range is replaced, not added to: running it again gives the same rows,
provided the website's time zone here is Matomo's for the site. `--undo`
deletes everything imported for the website.
"""
import argparse
import getpass
import hashlib
import hmac
import logging
import os
import sys
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Dict, Iterable, Iterator, List, Optional
from urllib.parse import urlsplit

from sqlalchemy import text

from app.config import settings
from app.database import SessionLocal, set_rls_context
from app.services import visitor_dimensions

logger = logging.getLogger(__name__)

SOURCE = "matomo"
#: Visits asked for per request. Matomo's own default ceiling is higher; a
#: smaller page keeps one slow response from timing out.
PAGE_SIZE = 500

DEVICES = {"desktop": "desktop", "smartphone": "mobile", "phablet": "mobile",
           "feature phone": "mobile", "tablet": "tablet"}
BROWSERS = ("Chrome", "Firefox", "Safari", "Edge", "Opera")


class ImportError_(RuntimeError):
    """A reason to stop, in a sentence for the person running it."""


def fetch_visits(matomo_url: str, token: str, site_id: int, day: date) -> Iterator[dict]:
    """Every visit Matomo has for the site on the day, a page at a time."""
    import httpx

    endpoint = matomo_url.rstrip("/") + "/index.php"
    offset = 0
    with httpx.Client(timeout=60, follow_redirects=False) as client:
        while True:
            response = client.post(endpoint, data={
                "module": "API", "method": "Live.getLastVisitsDetails", "format": "JSON",
                "idSite": str(site_id), "period": "day", "date": day.isoformat(),
                "filter_limit": str(PAGE_SIZE), "filter_offset": str(offset),
                "filter_sort_order": "asc", "token_auth": token,
            })
            if response.status_code != 200:
                raise ImportError_(f"Matomo answered {response.status_code} for {day}")
            visits = response.json()
            if isinstance(visits, dict):
                raise ImportError_(f"Matomo refused: {visits.get('message') or visits}")
            yield from visits
            if len(visits) < PAGE_SIZE:
                return
            offset += PAGE_SIZE


def _major(version) -> Optional[str]:
    head = str(version or "").split(".", 1)[0].strip()
    return head if head.isdigit() else None


def _browser(name: Optional[str]) -> Optional[str]:
    name = (name or "").strip()
    if not name or name.lower() == "unknown":
        return None
    for family in BROWSERS:
        if family.lower() in name.lower():
            return family
    return name[:100]


def _os(name: Optional[str]) -> Optional[str]:
    lowered = (name or "").strip().lower()
    if lowered.startswith("mac"):
        return "macOS"
    if lowered.startswith("gnu/linux") or lowered in ("ubuntu", "debian", "fedora"):
        return "Linux"
    return visitor_dimensions._os_family(name or "")


def _width(resolution: Optional[str]) -> Optional[int]:
    head = str(resolution or "").lower().split("x", 1)[0]
    return int(head) if head.isdigit() and 0 < int(head) < 20000 else None


def visitor_hash(matomo_url: str, site_id: int, visit: dict, day: date) -> str:
    """The daily hash for a Matomo visitor: theirs, the day and our secret.

    Matomo's own id goes in and does not come out, and a new day is a new
    visitor, as it is for traffic recorded here."""
    who = visit.get("visitorId") or f"visit-{visit.get('idVisit')}"
    message = f"{SOURCE}|{matomo_url}|{site_id}|{who}|{day.isoformat()}".encode()
    return hmac.new(settings.SECRET_KEY.encode(), message, hashlib.sha256).hexdigest()


def pageviews_of(visit: dict, website_id: int, vhash: str) -> List[dict]:
    """The pageviews in one Matomo visit, as rows for our table."""
    rows = []
    previous = visit.get("referrerUrl") or None
    country = (visit.get("countryCode") or "").upper()
    for action in visit.get("actionDetails") or []:
        if action.get("type") != "action" or not action.get("url"):
            continue
        parts = urlsplit(action["url"])
        if parts.scheme not in ("http", "https"):
            continue
        stamp = action.get("timestamp") or visit.get("firstActionTimestamp")
        try:
            at = datetime.fromtimestamp(int(stamp), tz=timezone.utc)
        except (TypeError, ValueError):
            continue
        rows.append({
            "website_id": website_id,
            "path": (parts.path or "/")[:2048],
            "referrer": previous[:2048] if previous else None,
            "country": country if len(country) == 2 and country.isalpha() else None,
            "device_type": DEVICES.get((visit.get("deviceType") or "").lower()),
            "browser": _browser(visit.get("browserName")),
            "browser_version": _major(visit.get("browserVersion")),
            "os": _os(visit.get("operatingSystemName")),
            "os_version": _major(visit.get("operatingSystemVersion")),
            "language": visitor_dimensions.normalise_language(visit.get("languageCode")),
            "hostname": visitor_dimensions.normalise_hostname(parts.hostname),
            "screen_width": _width(visit.get("resolution")),
            "utm_source": (visit.get("campaignSource") or None),
            "utm_medium": (visit.get("campaignMedium") or None),
            "utm_campaign": (visit.get("campaignName") or None),
            "visitor_hash": vhash,
            "timestamp": at,
            "imported_from": SOURCE,
        })
        previous = action["url"]
    return rows


INSERT = text(
    "INSERT INTO pageviews (website_id, path, referrer, country, device_type, browser,"
    " browser_version, os, os_version, language, hostname, screen_width, utm_source,"
    " utm_medium, utm_campaign, visitor_hash, timestamp, imported_from)"
    " VALUES (:website_id, :path, :referrer, :country, :device_type, :browser,"
    " :browser_version, :os, :os_version, :language, :hostname, :screen_width,"
    " :utm_source, :utm_medium, :utm_campaign, :visitor_hash, :timestamp, :imported_from)"
)


def import_range(db, website_id: int, matomo_url: str, token: str, site_id: int,
                 first: date, last: date, fetch: Optional[Callable] = None,
                 say: Callable[[str], None] = lambda line: None) -> Dict[str, int]:
    """Import every day from first to last, each day committed on its own.

    What an earlier run imported for the range is deleted first, once, so a
    run replaces rather than adds. Matomo counts its days in the site's time
    zone there, and the range is cut in the website's time zone here: with
    the two set alike, which is what moving a site means, a second run gives
    exactly the rows of the first.
    """
    from app.utils.date_helpers import day_start, site_timezone

    set_rls_context(db, context="job")
    website = db.execute(text("SELECT id, timezone FROM websites WHERE id = :w"), {"w": website_id}).one()
    tz = site_timezone(website)
    db.execute(
        text("DELETE FROM pageviews WHERE website_id = :w AND imported_from = :s"
             " AND timestamp >= :a AND timestamp < :b"),
        {"w": website_id, "s": SOURCE, "a": day_start(first, tz),
         "b": day_start(last + timedelta(days=1), tz)},
    )
    db.commit()

    fetch = fetch or fetch_visits
    total = {"days": 0, "empty_days": 0, "visits": 0, "pageviews": 0}
    day = first
    while day <= last:
        visits = 0
        rows: List[dict] = []
        for visit in fetch(matomo_url, token, site_id, day):
            visits += 1
            rows.extend(pageviews_of(visit, website_id, visitor_hash(matomo_url, site_id, visit, day)))
        if rows:
            db.execute(INSERT, rows)
        db.commit()
        total["days"] += 1
        total["visits"] += visits
        total["pageviews"] += len(rows)
        if not rows:
            total["empty_days"] += 1
        say(f"{day}: {visits} visits, {len(rows)} pageviews")
        day += timedelta(days=1)
    return total


def undo(db, website_id: int) -> int:
    set_rls_context(db, context="job")
    result = db.execute(
        text("DELETE FROM pageviews WHERE website_id = :w AND imported_from = :s"),
        {"w": website_id, "s": SOURCE},
    )
    db.commit()
    return result.rowcount or 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="./argus import-matomo", description=__doc__.split("\n\n")[0])
    parser.add_argument("--website", type=int, required=True, help="the website's id here")
    parser.add_argument("--matomo-url", help="Matomo's address, e.g. https://stats.example.org")
    parser.add_argument("--site-id", type=int, help="the site's id in Matomo")
    parser.add_argument("--from", dest="first", help="first day, YYYY-MM-DD")
    parser.add_argument("--to", dest="last", help="last day, YYYY-MM-DD (default: yesterday)")
    parser.add_argument("--undo", action="store_true", help="delete everything imported for the website")
    args = parser.parse_args(argv)

    db = SessionLocal()
    try:
        set_rls_context(db, context="job")
        name = db.execute(text("SELECT name FROM websites WHERE id = :w"), {"w": args.website}).scalar()
        if name is None:
            print(f"There is no website {args.website} here.", file=sys.stderr)
            return 2
        if args.undo:
            print(f"Deleted {undo(db, args.website)} imported pageviews from {name}.")
            return 0
        if not (args.matomo_url and args.site_id and args.first):
            parser.error("--matomo-url, --site-id and --from are needed to import")
        first = date.fromisoformat(args.first)
        last = date.fromisoformat(args.last) if args.last else date.today() - timedelta(days=1)
        if last < first:
            parser.error("--to is before --from")
        token = os.environ.get("MATOMO_TOKEN") or getpass.getpass("Matomo token_auth (not shown): ")
        if not token:
            parser.error("a token is needed")

        print(f"Importing Matomo site {args.site_id} into {name}, {first} to {last}.")
        try:
            total = import_range(db, args.website, args.matomo_url, token, args.site_id,
                                 first, last, say=print)
        except ImportError_ as e:
            print(f"Stopped: {e}. Days before it are imported; run again to continue.", file=sys.stderr)
            return 1
        print(f"Done: {total['pageviews']} pageviews from {total['visits']} visits over "
              f"{total['days']} days.")
        if total["empty_days"]:
            print(f"{total['empty_days']} days had no pageviews in Matomo's visit log. If Matomo "
                  "deletes old raw data, those days have reports there and nothing to import.")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
