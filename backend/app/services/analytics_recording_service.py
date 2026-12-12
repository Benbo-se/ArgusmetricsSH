"""
Analytics recording service for tracking pageviews and custom events.

Handles visitor hashing, device/browser detection, GeoIP lookup, and
writing pageview/event records to the database.
"""
import logging
from typing import Optional, Dict, Tuple
from datetime import datetime, timezone
from urllib.parse import urlparse, parse_qs, urlencode
from sqlalchemy import text
from sqlalchemy.orm import Session
from user_agents import parse

from fastapi import HTTPException

from app.config import settings
from app.models.pageview import Pageview
from app.models.website import Website
from app.models.user import User
from app.models.custom_event import CustomEvent
from app.models.funnel import Funnel
from app.utils.security import generate_visitor_hash
from app.services.website_lookup import resolve_tracking_code
from app.services.usage_service import LIMIT_MESSAGE, may_record
from app.services import block_rules, visitor_dimensions
from app.services.goals_service import record_page_goals

logger = logging.getLogger(__name__)

#: What a client is told when one of the website's own rules turned the
#: request away. Said openly, unlike a hosting address: the rule is the
#: owner's, and "why is my own visit not counted" should have an answer in
#: the browser's network tab.
BLOCKED_MESSAGE = "Tracking skipped (Blocked)"

SENSITIVE_PARAMS = frozenset({
    'token', 'key', 'secret', 'password', 'pwd', 'passwd',
    'auth', 'session', 'sid', 'code', 'api_key', 'apikey',
    'access_token', 'refresh_token', 'private_token', 'nonce',
    'signature', 'sig', 'credential', 'otp', 'email', 'mail', 'hash',
})


def sanitize_path(path: str) -> str:
    """Strip sensitive query parameters from a tracked path."""
    if '?' not in path:
        return path
    base, _, query = path.partition('?')
    params = parse_qs(query, keep_blank_values=True)
    cleaned = {k: v for k, v in params.items() if k.lower() not in SENSITIVE_PARAMS}
    if not cleaned:
        return base
    return base + '?' + urlencode(cleaned, doseq=True)


def pathname(path: str) -> str:
    """The path without its query string, which is what a page is."""
    return (path or "").partition("?")[0]


def _is_routable(ip_address: str) -> bool:
    """Whether an address is worth looking up at all.

    This used to be a string prefix check, and '172.16.' matched exactly one
    sixteenth of the private 172.16.0.0/12 block. Docker's default bridge is
    172.17.0.0/16, so an address from our own container network fell straight
    through it. The stdlib knows the whole list, including loopback, link-local
    and carrier-grade NAT.
    """
    import ipaddress

    try:
        address = ipaddress.ip_address(ip_address)
    except ValueError:
        return False
    return not (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
        or address.is_unspecified
    )


#: One open reader for the process, keyed by path so a changed setting takes
#: effect. The file was reopened and memory-mapped on every single pageview,
#: which is a syscall and a parse on the hottest path in the application to
#: read one integer.
_MMDB_CACHE: Dict[str, object] = {}


def _mmdb_reader():
    """The configured MaxMind-format reader, or None if there is not one."""
    import os

    path = settings.GEOIP_DB_PATH
    if not path:
        return None

    cached = _MMDB_CACHE.get(path)
    if cached is not None:
        return cached

    if not os.path.exists(path):
        logger.debug(f"Country database not found at {path}")
        return None

    try:
        import geoip2.database

        reader = geoip2.database.Reader(path)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Could not open country database at {path}: {e}")
        return None

    _MMDB_CACHE[path] = reader
    return reader


def traffic_class_of(db: Session, ip_address: str) -> Optional[str]:
    """'datacenter' when the address belongs to a listed hosting provider.

    None for everything else, which includes: the classification turned off,
    an address that is not public, and a table nobody has loaded yet. All
    three leave an instance counting exactly as it did before this existed.

    Takes the address in the form the country lookup takes it, whole and
    before anything is truncated or hashed, and like the country lookup it
    asks a table on this machine. The address is not stored and neither is
    the network it belongs to: the answer is one word.
    """
    if not settings.DATACENTER_FILTER or not _is_routable(ip_address):
        return None

    from app.services import hosting_networks_service

    return hosting_networks_service.lookup(db, ip_address)


def kept_out(db: Session, tracking_code: str, ip_address: str) -> bool:
    """Whether a request from this address is left out for this website.

    For the endpoints that record something other than a pageview: a custom
    event, a goal, a purchase, a scroll depth. From a hosting address those
    are not recorded at all, unless the website has turned the exclusion off.

    The address is classified first and the website only resolved for the few
    that are labelled, so an ordinary visitor pays for one lookup here and no
    more. An unknown tracking code is not this function's business: it says
    False and the caller reports the code as it always has.
    """
    if traffic_class_of(db, ip_address) is None:
        return False
    website = resolve_tracking_code(db, tracking_code)
    return bool(website and website.exclude_datacenter)


class AnalyticsRecordingService:
    """Service for recording pageviews and custom events."""

    def __init__(self, db: Session):
        self.db = db
        #: Whether the pageview this service last recorded was labelled and
        #: left out of the statistics. The router reads it to decide what to
        #: tell the open dashboards, because the answer to the client has to
        #: be the same either way and so cannot carry it.
        self.last_pageview_kept_out = False


    def complete_scroll_depth(
        self,
        tracking_code: str,
        path: str,
        depth: int,
        ip_address: str,
        user_agent: str,
    ) -> Tuple[bool, str]:
        """Fill in how far down the visitor read, on a pageview already written.

        The depth is only known when the visitor leaves, and the row has
        existed since the page loaded. This completes it rather than recording
        anything new, so it costs nothing against the monthly limit: the visit
        was already counted.

        The row is found by recomputing the visitor hash from this request,
        exactly as record_pageview computes it. That keeps the browser from
        having to hold a row id and from learning anything it did not already
        know: the hash is derived on the server from the address and the user
        agent it is already sending.

        Only ever increases the value. A page left and returned to would
        otherwise report the second, shallower visit.
        """
        website = resolve_tracking_code(self.db, tracking_code)
        if website is None or not website.is_active or not website.is_verified:
            return False, "Invalid tracking code"

        if depth is None or depth < 1 or depth > 100:
            return False, "Scroll depth must be between 1 and 100"

        visitor_hash = self._generate_visitor_hash(ip_address, user_agent, website.domain)

        # Through a SECURITY DEFINER function, the same way this schema
        # resolves a tracking code, a share token or an invitation. An UPDATE
        # policy for the tracking context looks like the direct route and is
        # not: Postgres fetches the rows to evaluate the WHERE clause, that
        # fetch is governed by SELECT policies, and the tracking context has
        # none on purpose. The update would match nothing while every security
        # test still passed.
        #
        # The function decides what may change rather than the caller: one
        # row, this website, this visitor, this path, within thirty minutes,
        # and only upward.
        updated = self.db.execute(
            text(
                "SELECT argus_complete_scroll_depth(:w, :h, :p, :depth)"
            ),
            {"depth": depth, "w": website.id, "h": visitor_hash, "p": path},
        ).scalar()
        self.db.commit()

        # Nothing matched is not a failure. The visit may have aged out, or a
        # deeper value may already be recorded, and neither is worth an error
        # in a browser that is in the middle of navigating away.
        if updated:
            logger.debug(f"Scroll depth {depth} recorded for website {website.id}")
        return True, "Recorded"

    def mark_engaged(
        self,
        tracking_code: str,
        path: str,
        ip_address: str,
        user_agent: str,
    ) -> Tuple[bool, str]:
        """Note that someone touched the page, on a pageview already written.

        The same shape as complete_scroll_depth, for the same reasons: the
        row exists since the page loaded, it is found by recomputing the
        visitor hash from this request, and the change goes through a
        function that decides for itself what may change. Here that is one
        row, from unknown to true, and never back.

        Costs nothing against the monthly limit. The visit was counted when
        the page loaded, and a visitor who is really there should not cost
        more than one who is not.
        """
        website = resolve_tracking_code(self.db, tracking_code)
        if website is None or not website.is_active or not website.is_verified:
            return False, "Invalid tracking code"

        visitor_hash = self._generate_visitor_hash(ip_address, user_agent, website.domain)
        self.db.execute(
            text("SELECT argus_mark_engaged(:w, :h, :p)"),
            {"w": website.id, "h": visitor_hash, "p": path},
        ).scalar()
        self.db.commit()
        return True, "Recorded"

    def _generate_visitor_hash(self, ip_address: str, user_agent: str, website_domain: str) -> str:
        return generate_visitor_hash(ip_address, user_agent, website_domain)

    def _detect_device_type(self, screen_width: Optional[int], user_agent: str) -> str:
        """Detect device type from screen width and User-Agent."""
        if screen_width is not None:
            if screen_width < 768:
                return "mobile"
            elif screen_width < 1024:
                return "tablet"
            else:
                return "desktop"

        try:
            ua = parse(user_agent)
            if ua.is_mobile:
                return "mobile"
            elif ua.is_tablet:
                return "tablet"
            else:
                return "desktop"
        except Exception as e:
            logger.warning(f"Failed to parse User-Agent: {e}")
            return "desktop"

    def _detect_browser(self, user_agent: str) -> str:
        """Detect browser name from User-Agent string."""
        try:
            ua = parse(user_agent)
            browser = ua.browser.family

            if "Chrome" in browser:
                return "Chrome"
            elif "Firefox" in browser:
                return "Firefox"
            elif "Safari" in browser:
                return "Safari"
            elif "Edge" in browser:
                return "Edge"
            elif "Opera" in browser:
                return "Opera"
            else:
                return browser if browser else "Unknown"

        except Exception as e:
            logger.warning(f"Failed to detect browser: {e}")
            return "Unknown"

    def _get_country_from_ip(self, ip_address: str) -> Optional[str]:
        """Get country code from IP address.

        Two sources, both on this machine. No lookup ever crosses the network,
        so a visitor's address never leaves the server, which is the reason
        country data works this way and not the easy way.

        An mmdb file wins when the operator has configured one: choosing it is
        a deliberate act, and a commercial database knows things the registry
        data cannot, notably that a US-allocated block is being announced from
        Stockholm.

        Otherwise the table built from the registries' own published
        allocations answers, which needs no account and no vendor.

        None means Unknown, and both a missing file and an empty table say it.
        """
        if not _is_routable(ip_address):
            logger.debug(f"Skipping country lookup for non-public IP: {ip_address}")
            return None

        reader = _mmdb_reader()
        if reader is not None:
            try:
                country_code = reader.country(ip_address).country.iso_code
                logger.debug(f"mmdb lookup: {ip_address} -> {country_code}")
                return country_code
            except Exception:
                # An address the file has no record of is the normal case for
                # unallocated space, not an error worth a log line each time.
                return None

        from app.services import ip_country_service

        return ip_country_service.lookup(self.db, ip_address)

    def record_pageview(
        self,
        tracking_code: str,
        path: str,
        referrer: Optional[str],
        screen_width: Optional[int],
        ip_address: str,
        user_agent: str,
        utm_source: Optional[str] = None,
        utm_medium: Optional[str] = None,
        utm_campaign: Optional[str] = None,
        utm_content: Optional[str] = None,
        utm_term: Optional[str] = None,
        screen_height: Optional[int] = None,
        scroll_depth: Optional[int] = None,
        properties: Optional[Dict] = None,
        language: Optional[str] = None,
        hostname: Optional[str] = None
    ) -> Tuple[bool, str]:
        """Record a new pageview.

        `language` and `hostname` are normalised again here, whatever the
        caller did, so nothing longer or finer than visitor_dimensions allows
        can reach the table by a route that skipped the request schema.
        """
        path = sanitize_path(path)
        logger.info(f"Recording pageview: tracking_code={tracking_code}, path={path}")
        self.last_pageview_kept_out = False
        self.last_pageview_blocked = None

        try:
            # Resolved through a SECURITY DEFINER function, so the tracking
            # context needs no read access to websites at all. See
            # app/services/website_lookup.py.
            website = resolve_tracking_code(self.db, tracking_code)
            if website and not website.is_active:
                website = None

            if not website:
                logger.warning(f"Invalid or inactive tracking code: {tracking_code}")
                return False, "Invalid tracking code"


            # Per-account monthly limit. Checked after resolving so an invalid
            # code and a full account are reported differently, and before
            # writing so a refused event costs nothing.
            if not may_record(self.db, website.owner_email):
                return False, LIMIT_MESSAGE

            if not website.is_verified:
                logger.warning(
                    f"Domain not verified for website {website.id} ({website.domain}). "
                    f"Blocking tracking until owner verifies DNS record."
                )
                return False, "Domain not verified. Please verify domain ownership via DNS before tracking."

            # The website's own rules (#221). Before anything is derived from
            # the request: a blocked pageview is not stored, not counted
            # against the limit and starts no visit.
            rule = block_rules.matching_rule(
                website.block_rules,
                ip=ip_address,
                country=(
                    (lambda: self._get_country_from_ip(ip_address))
                    if ip_address else None
                ),
                path=path,
                referrer=referrer,
                hostname=hostname,
            )
            if rule is not None:
                block_rules.note_hit(self.db, rule, website.id)
                self.db.commit()
                self.last_pageview_blocked = block_rules.describe(rule)
                return True, BLOCKED_MESSAGE

            visitor_hash = self._generate_visitor_hash(ip_address, user_agent, website.domain)
            device_type = self._detect_device_type(screen_width, user_agent)
            browser = self._detect_browser(user_agent)
            country = self._get_country_from_ip(ip_address)
            from_ua = visitor_dimensions.from_user_agent(user_agent)

            # Labelled, not dropped: the row can be shown as what it is later
            # and the label can be recounted, where a dropped row is gone.
            # Classified here, beside the country, from the same address.
            traffic_class = traffic_class_of(self.db, ip_address)
            # The label is written whatever the website's setting, so the
            # setting can be changed afterwards. What the setting decides is
            # whether anything follows from the row.
            self.last_pageview_kept_out = bool(
                traffic_class and website.exclude_datacenter
            )

            pageview = Pageview(
                website_id=website.id,
                path=path,
                referrer=referrer if referrer else None,
                country=country,
                device_type=device_type,
                browser=browser,
                os=from_ua["os"],
                os_version=from_ua["os_version"],
                browser_version=from_ua["browser_version"],
                language=visitor_dimensions.normalise_language(language),
                hostname=visitor_dimensions.normalise_hostname(hostname),
                visitor_hash=visitor_hash,
                timestamp=datetime.now(timezone.utc),
                utm_source=utm_source,
                utm_medium=utm_medium,
                utm_campaign=utm_campaign,
                utm_content=utm_content,
                utm_term=utm_term,
                screen_width=screen_width,
                screen_height=screen_height,
                scroll_depth=scroll_depth,
                properties=properties,
                traffic_class=traffic_class
            )

            self.db.add(pageview)
            # A crawler walking /pricing then /signup is not a visitor moving
            # through a funnel.
            if not self.last_pageview_kept_out:
                self._record_funnel_steps(website.id, path, visitor_hash)
                self._record_page_goals(website.id, path, visitor_hash)
            self.db.commit()

            logger.info(
                f"Pageview recorded: website_id={website.id}, "
                f"path={path}, device={device_type}, browser={browser}"
            )
            return True, "Pageview recorded"

        except Exception as e:
            self.db.rollback()
            logger.error(f"Error recording pageview: {e}", exc_info=True)
            return False, "Failed to record pageview"

    def _record_page_goals(self, website_id: int, path: str, visitor_hash: str) -> None:
        """Count this pageview towards the goals that are a page (#208).

        Inside the pageview's transaction and behind a savepoint: a goal
        problem must not cost the pageview, and a failed statement would
        otherwise leave the transaction unusable for the commit that follows.
        """
        try:
            with self.db.begin_nested():
                reached = record_page_goals(self.db, website_id, path, visitor_hash)
            if reached:
                logger.info(f"Page goal reached: website_id={website_id}, goals={reached}")
        except Exception as e:
            logger.error(f"Error recording page goals: {e}", exc_info=True)

    def _record_funnel_steps(self, website_id: int, path: str, visitor_hash: str) -> None:
        """
        Record funnel progress for a pageview.

        Funnels are defined as a list of {step, name, path} entries; a visitor
        reaching one of those paths counts as reaching that step. This is the
        write side of the funnel feature — without it, funnel_events stays
        empty and every funnel reports 0% forever (which is exactly what it
        did before this existed).

        Only one row is kept per (funnel, visitor, step): the stats query
        counts distinct visitors, so repeat visits to the same step add
        nothing but table bloat.

        Runs inside the caller's transaction (committed with the pageview),
        but never propagates: a funnel problem must not cost us the pageview.
        """
        try:
            funnels = self.db.query(Funnel).filter(
                Funnel.website_id == website_id,
                Funnel.is_active == True
            ).all()

            # Compared as pathnames: a visitor who lands on /pricing?fbclid=abc
            # has reached the /pricing step. Events recorded before this
            # compared the whole string stay as they are; a landing that was
            # missed then is not recoverable from funnel_events.
            page = pathname(path)
            for funnel in funnels:
                steps = funnel.steps or []
                for step in steps:
                    if pathname(step.get("path")) != page:
                        continue

                    step_number = step.get("step")
                    # Insert-if-absent in the database. The tracking context
                    # may not read funnel_events, so checking from here found
                    # nothing and every visit added a row.
                    recorded = self.db.execute(
                        text(
                            "SELECT argus_record_funnel_step("
                            ":f, :v, :n, :name, :p, :done)"
                        ),
                        {
                            "f": funnel.id,
                            "v": visitor_hash,
                            "n": step_number,
                            "name": step.get("name") or f"Step {step_number}",
                            "p": page,
                            # Last step reached = this visitor completed the funnel.
                            "done": step_number == max(
                                (s.get("step") or 0) for s in steps
                            ),
                        },
                    ).scalar()
                    if recorded:
                        logger.info(
                            f"Funnel step recorded: funnel_id={funnel.id}, "
                            f"step={step_number}, path={path}"
                        )
        except Exception as e:
            logger.error(f"Error recording funnel steps: {e}", exc_info=True)

    def record_custom_event(
        self,
        tracking_code: str,
        event_name: str,
        properties: Optional[Dict],
        ip_address: str,
        user_agent: str,
        visitor_hash: Optional[str] = None,
    ) -> Tuple[bool, str]:
        """Record a custom event with optional properties.

        `visitor_hash` is for the server API, when an event arrives without a
        visitor's address and user agent: an order confirmed by a payment
        provider's webhook has neither. The caller then supplies the hash,
        and nothing is guessed about a device or a country nobody told us.
        """
        logger.info(f"Recording custom event: tracking_code={tracking_code}, event={event_name}")

        try:
            # Resolved through a SECURITY DEFINER function, so the tracking
            # context needs no read access to websites at all. See
            # app/services/website_lookup.py.
            website = resolve_tracking_code(self.db, tracking_code)
            if website and not website.is_active:
                website = None

            if not website:
                logger.warning(f"Invalid tracking code: {tracking_code}")
                return False, "Invalid tracking code"


            # Per-account monthly limit. Checked after resolving so an invalid
            # code and a full account are reported differently, and before
            # writing so a refused event costs nothing.
            if not may_record(self.db, website.owner_email):
                return False, LIMIT_MESSAGE

            if not website.is_verified:
                logger.warning(
                    f"Domain not verified for website {website.id} ({website.domain}). "
                    f"Blocking custom event tracking."
                )
                return False, "Domain not verified"

            if visitor_hash is None:
                visitor_hash = self._generate_visitor_hash(ip_address, user_agent, website.domain)
            device_type = self._detect_device_type(None, user_agent) if user_agent else None
            browser = self._detect_browser(user_agent) if user_agent else None
            country = self._get_country_from_ip(ip_address) if ip_address else None

            path = properties.get('path') if properties else None
            referrer = properties.get('referrer') if properties else None

            custom_event = CustomEvent(
                website_id=website.id,
                event_name=event_name,
                properties=properties,
                path=path,
                referrer=referrer,
                country=country,
                device_type=device_type,
                browser=browser,
                visitor_hash=visitor_hash,
                timestamp=datetime.now(timezone.utc)
            )

            self.db.add(custom_event)
            self.db.commit()

            logger.info(f"Custom event recorded: website_id={website.id}, event={event_name}")
            return True, "Event recorded"

        except Exception as e:
            self.db.rollback()
            logger.error(f"Error recording custom event: {e}", exc_info=True)
            return False, "Failed to record event"
