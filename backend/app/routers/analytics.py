"""
Analytics router for pageview tracking and statistics retrieval.

Provides endpoints for:
- POST /track - Record pageview (NO authentication, uses tracking_code)
- GET /stats/{website_id} - Get dashboard statistics (authentication required)
- GET /realtime/{website_id} - Get realtime statistics (authentication required)
"""
import logging
from typing import List, Optional
from datetime import datetime, timedelta, timezone
from starlette.concurrency import run_in_threadpool
from fastapi import APIRouter, Depends, HTTPException, status, Request, Header, Cookie, Query

from app.services.usage_service import LIMIT_MESSAGE
from app.services.analytics_recording_service import BLOCKED_MESSAGE
from app.services import block_rules, visitor_dimensions
from app.services.filters import FilterSet, counted
from app.utils.date_helpers import as_utc, parse_api_window, site_timezone
from app.utils.csv_safe import SafeWriter
from sqlalchemy.orm import Session

from app.database import get_db, set_rls_context
from app.services.analytics_service import AnalyticsService
from app.services.website_service import WebsiteService
from app.services.token_service import TokenService
from app.services.alert_service import AlertService
from app.schemas.analytics import (
    ScrollDepthRequest,
    EngagedRequest,
    WebVitalsRequest,
    PageviewTrackRequest,
    PageviewTrackResponse,
    DashboardStatsResponse,
    RealtimeStatsResponse,
    GoalCreate,
    GoalResponse,
    GoalConversionRequest,
    GoalConversionResponse,
    GoalStatsResponse,
    ApiTokenCreate,
    ApiTokenResponse,
    ApiTokenListItem,
    AlertSettingsUpdate,
    WebhookTestRequest,
    AlertSettingsResponse,
    CustomEventsSummary,
    CustomEventDetail,
)
from app.schemas.ecommerce import EcommerceEventRequest, EcommerceEventResponse
from app.services.ecommerce_service import EcommerceService
from app.models.user import User
from app.routers.auth import get_current_user
from app.services.team_service import TeamService
from app.models.website_member import MemberRole

from app.utils.security import mask_email
logger = logging.getLogger(__name__)

# Create router

def _failure_status(message: str) -> int:
    """The status code a refused recording deserves.

    An account over its monthly limit sent a perfectly valid request, so 400
    would be a lie and would read to whoever is debugging as a bug in their
    tracking snippet. 429 says what actually happened, and it is the code a
    client should already know not to retry against.
    """
    if message == LIMIT_MESSAGE:
        return status.HTTP_429_TOO_MANY_REQUESTS
    return status.HTTP_400_BAD_REQUEST


router = APIRouter()

# Known bot user agents to filter out from analytics
KNOWN_BOTS = [
    'googlebot', 'bingbot', 'yandex', 'baiduspider', 'duckduckbot',
    'facebookexternalhit', 'twitterbot', 'linkedinbot', 'slackbot',
    'telegrambot', 'whatsapp', 'discordbot', 'skypeuripreview',
    'crawler', 'spider', 'bot', 'scraper', 'phantom', 'headless',
    'selenium', 'puppeteer', 'playwright', 'curl', 'wget',
    'python-requests', 'java', 'go-http-client', 'axios',
    'ahrefsbot', 'semrushbot', 'mj12bot', 'dotbot', 'rogerbot',
    'screaming frog', 'sitebulb', 'petalbot', 'applebot',
    # Crawlers that run JavaScript, named rather than left to the generic
    # words above. Meta's meta-externalagent sent about 175,000 pageviews to
    # one instance in nine days of September 2026 and was only refused
    # because its user agent links to a page with "crawler" in the URL (#103).
    'meta-externalagent', 'meta-externalfetcher', 'gptbot', 'chatgpt-user',
    'oai-searchbot', 'claudebot', 'claude-web', 'anthropic-ai', 'perplexitybot',
    'bytespider', 'amazonbot', 'ccbot', 'diffbot', 'dataforseobot', 'yisouspider',
    'google-extended', 'googleother', 'lighthouse',
]


def is_bot_user_agent(user_agent: str) -> bool:
    """
    Check if user agent matches known bot patterns.

    Returns True if the user agent contains any known bot identifier.
    """
    if not user_agent:
        return False

    ua_lower = user_agent.lower()
    return any(bot in ua_lower for bot in KNOWN_BOTS)


def dnt_requested(request: Request) -> bool:
    """Whether the request carries Do Not Track.

    Checked by every tracking endpoint. /track and /track-scroll did; custom
    events, goals and ecommerce did not, so a browser running an old cached
    tracker, from before it checked DNT itself, still had those recorded.
    """
    return (request.headers.get("DNT") or request.headers.get("dnt")) == "1"


def bot_reason(user_agent: str) -> Optional[str]:
    """Why this user agent is a bot, or None.

    One check for every tracking endpoint. Pageviews and ecommerce events had
    their own copies of it; custom events, goals and scroll depth had none, so
    a crawler that clicked through a page converted goals (#103).
    """
    if is_bot_user_agent(user_agent):
        return "Bot: known pattern"
    try:
        from user_agents import parse

        ua = parse(user_agent or "")
        if ua.is_bot:
            return f"Bot: {ua.browser.family}"
    except Exception:
        pass
    return None


#: What the debug console says about a request left out for where it came
#: from. Only the website's own logged-in console sees it. The response to
#: the client does not say it: see hosting_reason.
HOSTING_DETAIL = "Hosting provider address"


def hosting_reason(db: Session, tracking_code: str, client_ip: str) -> Optional[str]:
    """Why this request is left out on account of its address, or None.

    The second check on every tracking endpoint except /track, after the user
    agent. A crawler with a browser's user agent passes the first, and what
    is left to go on is that it runs at a hosting provider (#103). Answered
    the way a user-agent bot is answered, so the endpoints do not give two
    different refusals for one kind of traffic.

    /track does not use this. A pageview from such an address is stored with
    a label instead, and the client is told exactly what a visitor is told.
    """
    from app.services.analytics_recording_service import kept_out

    try:
        if kept_out(db, tracking_code, client_ip):
            return HOSTING_DETAIL
    except Exception as e:  # noqa: BLE001
        # Fails open, like the usage check: a lookup that cannot answer must
        # not cost a real visitor their event. The rollback is what makes
        # that true, since a failed statement aborts the transaction the
        # event is about to be written in.
        db.rollback()
        logger.warning(f"Hosting-network check failed, recording anyway: {e}")
    return None


def blocked_reason(
    db: Session, tracking_code: str, client_ip: str, hostname: Optional[str] = None
) -> Optional[str]:
    """Which of the website's own rules leaves this request out, or None (#221).

    For what is recorded without a pageview: an event, a goal, a purchase.
    Those carry an address and a hostname and no page or referrer, so the
    rules on address, country and hostname are the ones that can apply. A
    pageview is checked where it is recorded, with everything it carries.

    Counts the request against the rule. Fails open, as hosting_reason does
    and for the same reason.
    """
    from app.services import block_rules
    from app.services.analytics_recording_service import AnalyticsRecordingService
    from app.services.website_lookup import resolve_tracking_code

    try:
        website = resolve_tracking_code(db, tracking_code)
        if not website or not website.block_rules:
            return None
        rule = block_rules.matching_rule(
            website.block_rules,
            ip=client_ip,
            country=(
                (lambda: AnalyticsRecordingService(db)._get_country_from_ip(client_ip))
                if client_ip else None
            ),
            hostname=hostname,
        )
        if rule is None:
            return None
        block_rules.note_hit(db, rule, website.id)
        db.commit()
        return block_rules.describe(rule)
    except Exception as e:  # noqa: BLE001
        db.rollback()
        logger.warning(f"Block-rule check failed, recording anyway: {e}")
    return None


def get_analytics_service(db: Session = Depends(get_db)) -> AnalyticsService:
    """Dependency to get AnalyticsService instance."""
    return AnalyticsService(db)


def use_tracking_context(db: Session = Depends(get_db)) -> None:
    """Mark this request as coming from the public tracking script.

    These endpoints are unauthenticated and take input from any visitor's
    browser, so under row-level security they get the narrowest context there
    is: allowed to insert events, never allowed to read a customer's data.
    """
    set_rls_context(db, context="tracking")


def get_website_service(db: Session = Depends(get_db)) -> WebsiteService:
    """Dependency to get WebsiteService instance."""
    return WebsiteService(db)


from app.utils.network import get_client_ip  # trusted-proxy-aware client IP


def get_user_agent(request: Request) -> str:
    """Extract User-Agent from request."""
    return request.headers.get("User-Agent", "Unknown")


def anonymize_ip(ip: str) -> str:
    """
    Truncate an IP address for privacy before exposing it in debug payloads.

    The same truncation as the visitor hash (/24 and /48), from the same
    function. This had its own copy of the textual IPv6 split, with the same
    fault.
    """
    from app.utils.security import truncate_ip

    if not ip:
        return "unknown"
    truncated = truncate_ip(ip)
    return "unknown" if truncated == "invalid" else truncated


def summarize_user_agent(user_agent: str) -> str:
    """
    Reduce a raw User-Agent to a coarse browser/device family string so the
    debug stream does not leak the full fingerprintable UA.
    """
    if not user_agent:
        return "unknown"
    try:
        from user_agents import parse
        ua = parse(user_agent)
        device = "mobile" if ua.is_mobile else ("tablet" if ua.is_tablet else "desktop")
        return f"{ua.browser.family} on {ua.os.family} ({device})"
    except Exception:
        return "unknown"


async def check_track_rate_limit(request: Request):
    """Rate limit dependency for tracking endpoints (120 req/min per IP)."""
    from app.middleware.rate_limit import rate_limiter
    client_ip = get_client_ip(request)
    if rate_limiter.is_rate_limited(client_ip, limit=120, window_seconds=60):
        raise HTTPException(status_code=429, detail="Rate limit exceeded")


async def get_current_user_or_token(
    authorization: Optional[str] = Header(None),
    x_api_token: Optional[str] = Header(None),
    session_token: Optional[str] = Cookie(None),
    db: Session = Depends(get_db)
) -> User:
    """
    Authenticate user via Bearer token OR API token.

    Supports two authentication methods:
    1. Authorization: Bearer <session_token>
    2. X-API-Token: <api_token>

    Args:
        authorization: Authorization header value
        x_api_token: X-API-Token header value
        db: Database session

    Returns:
        User: Authenticated user

    Raises:
        HTTPException: If authentication fails
    """
    from app.models.api_token import ApiToken
    from app.routers.auth import get_auth_service
    from app.services.token_service import TokenService
    from app.services.website_lookup import resolve_api_token

    # Try API token first
    if x_api_token:
        token_hash = TokenService.hash_token(x_api_token)

        # Resolved through a SECURITY DEFINER function, because this runs
        # before any row-level security context exists. Reading the token's
        # website with a plain query is exactly what a context-less request
        # cannot do once websites is policied.
        owner = resolve_api_token(db, token_hash)

        if owner:
            user = db.query(User).filter(User.email == owner.owner_email).first()
            if user:
                # Declare who this request acts as. Without this the request
                # carries no context, matches no policy, and silently reads
                # nothing from every policied table.
                set_rls_context(db, context="user", user_email=user.email)

                token_obj = db.query(ApiToken).filter(
                    ApiToken.token == token_hash,
                    ApiToken.scope == ApiToken.SCOPE_READ,
                ).first()
                if token_obj:
                    token_obj.last_used_at = datetime.now(timezone.utc)
                    db.commit()

                # Scope marker: an API token is minted FOR ONE WEBSITE and
                # must not unlock the owner's other sites. Endpoints check
                # this via _enforce_token_scope.
                user._api_token_website_id = owner.website_id
                logger.debug(
                    f"Authenticated via API token (website {owner.website_id}): "
                    f"{mask_email(user.email)}"
                )
                return user

        # An account token (#212): the same identity on every website its
        # owner can read, so no website scope is set and each endpoint's own
        # access check decides, as for a signed-in session. It can still
        # only reach the endpoints that take a token, which only read.
        from app.services import account_tokens
        email = account_tokens.resolve(db, token_hash)
        if email:
            user = db.query(User).filter(User.email == email).first()
            if user:
                set_rls_context(db, context="user", user_email=user.email)
                account_tokens.touch(db, token_hash)
                user._api_token_website_id = None
                user._account_token = True
                logger.debug(f"Authenticated via account token: {mask_email(user.email)}")
                return user

        logger.warning(f"Invalid API token provided")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid API token"
        )

    # Fallback: Bearer header OR the dashboard's session cookie. Accepting the
    # cookie keeps these endpoints usable from a logged-in browser (the API
    # docs and any in-page fetch), matching every other authenticated route.
    if not authorization and not session_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated. Please log in."
        )

    # Called directly rather than through Depends, so every argument has to be
    # passed explicitly. Missing the db argument left get_current_user holding
    # an unresolved Depends object and broke CSV export with
    # "'Depends' object has no attribute 'info'".
    return get_current_user(authorization, session_token, get_auth_service(db), db)


def _enforce_token_scope(current_user: User, website_id: int) -> None:
    """When authenticated via a website-scoped API token, refuse access to any
    other website — even ones the token's owner could see with a session."""
    scope = getattr(current_user, "_api_token_website_id", None)
    if scope is not None and scope != website_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Website not found or access denied")


async def _tell_debug_console(
    db, tracking_code: str, kind: str, path: Optional[str],
    client_ip: str, user_agent: str, outcome: str, detail: Optional[str] = None,
    extra: Optional[dict] = None,
) -> None:
    """Show one tracking request in the website's live debug console.

    The console used to show only its own test pings: the tracking endpoints
    never sent it anything, although its documentation said it carried every
    event. Now every request it can explain goes there, real ones included,
    with what happened to it: recorded, skipped (Do Not Track, a bot) or
    refused, and why. "Why does my site record nothing?" is the question the
    console exists for, and the answer is usually here.

    Costs nothing while nobody is watching: the website is only looked up when
    some console is open, and the message only goes to that website's own,
    authenticated connections. The same reductions as the test pings apply:
    the address truncated, the user agent reduced to a browser family.

    Never raises. Whatever goes wrong here must not cost a visit.
    """
    try:
        from app.routers.websocket import broadcast_debug_event, debug_manager

        if not debug_manager.active_connections:
            return

        from app.services.website_lookup import resolve_tracking_code

        website = resolve_tracking_code(db, tracking_code)
        if not website or website.id not in debug_manager.active_connections:
            return

        await broadcast_debug_event(website.id, {
            "event_type": kind,
            "path": path,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "outcome": outcome,
            "detail": detail,
            "metadata": {
                "ip": anonymize_ip(client_ip),
                "user_agent": summarize_user_agent(user_agent),
                **(extra or {}),
            },
        })
    except Exception as e:  # pragma: no cover - defensive by design
        logger.warning(f"Debug console broadcast failed: {e}")


async def _tell_live_dashboards(
    db, tracking_code: str, kind: str, path: Optional[str] = None,
    event_name: Optional[str] = None,
    goal_ids: Optional[List[int]] = None,
) -> None:
    """Tell the website's open dashboards that something was just recorded.

    kind is "pageview" or "conversion". /ws/live existed, authenticated and
    access-checked, and nothing ever sent to it: broadcast_pageview had no
    caller. The first-visit guide listens for the first pageview, and every
    dashboard page for conversions, so a goal converting is something its
    owner sees happen.

    The same gate as the debug console: nothing is looked up unless some
    dashboard is listening, and it never raises.
    """
    try:
        from app.routers.websocket import manager

        if not manager.active_connections:
            return

        from app.services.website_lookup import resolve_tracking_code

        website = resolve_tracking_code(db, tracking_code)
        if not website or website.id not in manager.active_connections:
            return

        data = {"timestamp": datetime.now(timezone.utc).isoformat()}
        if kind == "pageview":
            data["path"] = path
        else:
            # The goal's own name, which is what the owner chose to call it.
            # Only looked up here, with someone listening.
            from app.models.goal import Goal

            # Which goals converted, when the caller knows: one event may
            # carry several goals that ask for different properties, and
            # only the ones it reached go up on the goals page.
            converted = db.query(Goal).filter(
                Goal.website_id == website.id,
                Goal.id.in_(goal_ids) if goal_ids else Goal.event_name == event_name,
            ).order_by(Goal.id).all()
            data["event_name"] = event_name
            data["goal_name"] = converted[0].name if converted else event_name
            if goal_ids:
                data["goal_ids"] = [g.id for g in converted]

        await manager.broadcast_to_website({"type": kind, "data": data}, website.id)
    except Exception as e:  # pragma: no cover - defensive by design
        logger.warning(f"Live dashboard broadcast failed: {e}")


@router.post("/track", response_model=PageviewTrackResponse, status_code=status.HTTP_200_OK, dependencies=[Depends(check_track_rate_limit), Depends(use_tracking_context)])
async def track_pageview(
    request: Request,
    track_request: PageviewTrackRequest,
    analytics_service: AnalyticsService = Depends(get_analytics_service)
) -> PageviewTrackResponse:
    """Record a pageview from the tracking script (NO authentication required)."""
    client_ip = get_client_ip(request)
    user_agent = get_user_agent(request)

    async def tell(outcome, detail=None):
        await _tell_debug_console(
            analytics_service.db, track_request.tracking_code, "pageview",
            track_request.path, client_ip, user_agent, outcome, detail,
        )

    # Check Do Not Track header
    dnt = request.headers.get("DNT") or request.headers.get("dnt")
    if dnt == "1":
        logger.debug("DNT header detected, skipping tracking")
        await tell("skipped", "Do Not Track")
        return PageviewTrackResponse(success=True, message="Tracking skipped (DNT)")

    # Bot filtering - skip tracking for bots/crawlers
    is_bot = False
    bot_reason = None

    # Method 1: Check against known bot patterns (fast blacklist)
    if is_bot_user_agent(user_agent):
        is_bot = True
        bot_reason = "Known bot pattern"
        logger.debug(f"Bot detected (blacklist): {user_agent[:50]}, skipping tracking")
        if not track_request.debug:
            await tell("skipped", "Bot: known pattern")
            return PageviewTrackResponse(success=True, message="Tracking skipped (Bot)")

    # Method 2: Use user_agents library for advanced detection
    try:
        from user_agents import parse
        ua = parse(user_agent)
        if ua.is_bot and not is_bot:
            is_bot = True
            bot_reason = f"Bot library detection: {ua.browser.family}"
            logger.debug(f"Bot detected (user_agents): {ua.browser.family}, skipping tracking")
            if not track_request.debug:
                await tell("skipped", f"Bot: {ua.browser.family}")
                return PageviewTrackResponse(success=True, message="Tracking skipped (Bot)")
    except Exception as e:
        logger.warning(f"Failed to parse User-Agent for bot detection: {e}")

    # Handle debug mode
    if track_request.debug:
        from app.routers.websocket import broadcast_debug_event
        from app.services.website_lookup import resolve_tracking_code

        # The request's own session, not a fresh one. A session opened here
        # would carry no row-level security context, so it would fail closed
        # on anything policied and report every debug request as an invalid
        # tracking code. It also leaked, since only the happy path closed it.
        website = resolve_tracking_code(
            analytics_service.db, track_request.tracking_code
        )

        if not website:
            return PageviewTrackResponse(success=False, message="Invalid tracking code")

        # Prepare debug event data
        debug_data = {
            "event_type": "pageview",
            "path": track_request.path,
            "referrer": track_request.referrer,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "outcome": "test",
            "detail": "Test event, not saved",
            "metadata": {
                "ip": anonymize_ip(client_ip),
                "user_agent": summarize_user_agent(user_agent),
                "device": "desktop" if track_request.screen_width and track_request.screen_width > 1024 else "mobile",
                "screen": f"{track_request.screen_width}x{track_request.screen_height}" if track_request.screen_width else "unknown",
                "utm_source": track_request.utm_source,
                "utm_medium": track_request.utm_medium,
                "utm_campaign": track_request.utm_campaign,
                "properties": track_request.properties
            },
            "validation": {
                "is_bot": is_bot,
                "bot_reason": bot_reason,
                "dnt_enabled": dnt == "1"
            }
        }

        # Broadcast to debug WebSocket
        await broadcast_debug_event(website.id, debug_data)

        logger.info(f"Debug event broadcasted: {track_request.path}")
        return PageviewTrackResponse(success=True, message="Debug event sent (not saved)")

    logger.info(f"Tracking pageview: code={track_request.tracking_code}, path={track_request.path}")

    success, message = await run_in_threadpool(analytics_service.record_pageview,
        tracking_code=track_request.tracking_code,
        path=track_request.path,
        referrer=track_request.referrer,
        screen_width=track_request.screen_width,
        ip_address=client_ip,
        user_agent=user_agent,
        utm_source=track_request.utm_source,
        utm_medium=track_request.utm_medium,
        utm_campaign=track_request.utm_campaign,
        utm_content=track_request.utm_content,
        utm_term=track_request.utm_term,
        screen_height=track_request.screen_height,
        scroll_depth=track_request.scroll_depth,
        properties=track_request.properties,
        # What the tracker sent, or else what the request itself says. The
        # fallbacks are for a browser still running a cached tracker from
        # before it sent these: the first Accept-Language preference and the
        # Origin every cross-site fetch carries. Neither header is stored.
        language=track_request.language
        or visitor_dimensions.language_from_accept_language(
            request.headers.get("accept-language")
        ),
        hostname=track_request.hostname
        or visitor_dimensions.hostname_from_origin(request.headers.get("origin")),
    )

    # Stored with a label and left out of the statistics. The website's own
    # debug console is told, since "why is this visit not on my dashboard" is
    # what it is for. The client is not: the response below is the one every
    # pageview gets, so a crawler cannot find out which addresses are counted.
    labelled = success and analytics_service.last_pageview_kept_out

    # Turned away by one of the website's own rules: nothing was stored.
    blocked = analytics_service.last_pageview_blocked if success else None
    if blocked:
        await tell("skipped", blocked)
        return PageviewTrackResponse(success=True, message=message)

    await tell(
        "recorded" if success else "refused",
        (f"{HOSTING_DETAIL}: stored, not counted" if labelled else None)
        if success else message,
    )

    if not success:
        raise HTTPException(status_code=_failure_status(message), detail=message)

    # The live view shows visitors, and so does the first-visit guide waiting
    # for its first pageview.
    if not labelled:
        await _tell_live_dashboards(
            analytics_service.db, track_request.tracking_code, "pageview", path=track_request.path
        )

    return PageviewTrackResponse(success=True, message=message)


#: The longest range the statistics API will cut into hours: a point per
#: hour for a year is 8760 of them, most of which nobody asked for.
MAX_HOURLY_DAYS = 31


@router.get("/stats/{website_id}", response_model=DashboardStatsResponse)
def get_dashboard_stats(
    request: Request,
    website_id: int,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    interval: Optional[str] = None,
    authorization: Optional[str] = Header(None),
    x_api_token: Optional[str] = Header(None),
    current_user: User = Depends(get_current_user_or_token),
    analytics_service: AnalyticsService = Depends(get_analytics_service),
    website_service: WebsiteService = Depends(get_website_service)
) -> DashboardStatsResponse:
    """Get dashboard statistics for a website (authentication required).

    `interval` is the width of a point in the time series: `day` (the
    default) or `hour`, which is offered for ranges of up to 31 days. An
    hourly point's `date` is the start of the hour in the website's zone,
    with its offset.

    The dashboard's filters are query parameters here too, spelled the same
    way: `country=SE`, `page__contains=/blog`, `referrer__not=...`,
    `browser__not_contains=bot`, and `properties` as a JSON object. The
    dimensions and operators are listed in app/services/filters.py.
    """
    logger.info(f"Dashboard stats request: website_id={website_id}, user={mask_email(current_user.email)}")
    
    # Verify website ownership
    website = website_service.get_website_by_id(website_id, current_user.email)
    if not website:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Website not found or access denied")
    _enforce_token_scope(current_user, website_id)
    
    # Parse dates or use defaults (last 30 days)
    try:
        start, end = parse_api_window(start_date, end_date, site_timezone(website))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid date format. Use ISO format (YYYY-MM-DD)")
    
    if interval not in (None, "day", "hour"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="interval must be day or hour")
    # An hour of slack: 31 calendar days are 31 times 24 hours and one more
    # when the clocks go back inside them.
    if interval == "hour" and as_utc(end) - as_utc(start) > timedelta(days=MAX_HOURLY_DAYS, hours=1):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"interval=hour takes a range of at most {MAX_HOURLY_DAYS} days",
        )

    # Get dashboard stats
    try:
        stats = analytics_service.get_dashboard_stats(
            website_id=website_id, start_date=start, end_date=end,
            filters=FilterSet.from_query(request.query_params),
            tz=site_timezone(website), bucket=interval or "day")
        return DashboardStatsResponse(**stats)
    except Exception as e:
        logger.error(f"Error getting dashboard stats: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to retrieve statistics")


@router.get("/query/{website_id}")
def query_stats(
    request: Request,
    website_id: int,
    metrics: Optional[str] = Query(
        None, description="Comma separated: visitors, pageviews, visits, bounce_rate, "
                          "visit_duration, views_per_visit. Default visitors,pageviews."),
    dimension: Optional[str] = Query(
        None, description="One of date, hour, page, referrer, source, country, device, browser, os, "
                          "language, hostname, utm_source, utm_medium, utm_campaign, utm_content, utm_term"),
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    order: Optional[str] = Query(None, description="A metric or the dimension, with :asc or :desc"),
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    authorization: Optional[str] = Header(None),
    x_api_token: Optional[str] = Header(None),
    current_user: User = Depends(get_current_user_or_token),
    website_service: WebsiteService = Depends(get_website_service),
    db: Session = Depends(get_db),
):
    """Choose the metrics, cut them by one dimension, filter them (#212).

    Filters are the dashboard's, written the same way in the query string:
    country=SE, page__contains=/blog, utm_source__not=newsletter. A visit
    belongs to the dimension value of its first pageview.
    """
    from app.services import stats_query

    website = website_service.get_website_by_id(website_id, current_user.email)
    if not website:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Website not found or access denied")
    _enforce_token_scope(current_user, website_id)
    tz = site_timezone(website)
    try:
        start, end = parse_api_window(start_date, end_date, tz)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid date format")

    filters = FilterSet.from_query(request.query_params)
    try:
        chosen = stats_query.parse_metrics(metrics)
        cut = stats_query.parse_dimension(dimension)
        answer = stats_query.run(
            db, website_id, tz, start, end, chosen, cut, filters,
            limit=limit, offset=offset, order=order,
        )
    except stats_query.QueryError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    return {
        "website_id": website_id,
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "time_zone": tz,
        "metrics": chosen,
        "dimension": cut.name if cut else None,
        "filters": [{"dimension": f.dimension, "operator": f.operator, "value": f.value}
                    for f in filters.filters],
        "limit": limit,
        "offset": offset,
        **answer,
    }


@router.get("/realtime/{website_id}", response_model=RealtimeStatsResponse)
def get_realtime_stats(
    website_id: int,
    authorization: Optional[str] = Header(None),
    x_api_token: Optional[str] = Header(None),
    current_user: User = Depends(get_current_user_or_token),
    analytics_service: AnalyticsService = Depends(get_analytics_service),
    website_service: WebsiteService = Depends(get_website_service)
) -> RealtimeStatsResponse:
    """Get realtime analytics for a website (authentication required)."""
    logger.info(f"Realtime stats request: website_id={website_id}, user={mask_email(current_user.email)}")
    
    # Verify website ownership
    website = website_service.get_website_by_id(website_id, current_user.email)
    if not website:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Website not found or access denied")
    _enforce_token_scope(current_user, website_id)
    
    # Get realtime stats
    try:
        stats = analytics_service.get_realtime_stats(website_id=website_id)
        return RealtimeStatsResponse(**stats)
    except Exception as e:
        logger.error(f"Error getting realtime stats: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to retrieve realtime statistics")


# ============================================
# GOAL TRACKING ENDPOINTS
# ============================================


@router.post("/track-engaged", status_code=status.HTTP_200_OK,
             dependencies=[Depends(check_track_rate_limit), Depends(use_tracking_context)])
async def track_engaged(
    request: Request,
    body: EngagedRequest,
    analytics_service: AnalyticsService = Depends(get_analytics_service),
):
    """Note that someone touched the page, on a pageview already recorded.

    Sent once per pageview, at the first key, pointer, touch or scroll on a
    visible page (#298). Not counted against the monthly limit, and refused
    for the same reasons a pageview is, so nothing arrives here that was not
    recorded there.

    Answers 200 when no row matched: the pageview may have been refused, or
    be older than the half hour the report may reach back.
    """
    client_ip = get_client_ip(request)
    user_agent = get_user_agent(request)

    async def tell(outcome, detail=None):
        await _tell_debug_console(
            analytics_service.db, body.tracking_code, "engaged", body.path,
            client_ip, user_agent, outcome, detail, {},
        )

    if dnt_requested(request):
        await tell("skipped", "Do Not Track")
        return {"success": True, "message": "Tracking skipped (DNT)"}

    bot = bot_reason(user_agent) or await run_in_threadpool(
        hosting_reason, analytics_service.db, body.tracking_code, client_ip
    )
    if bot:
        await tell("skipped", bot)
        return {"success": True, "message": "Tracking skipped (Bot)"}

    success, message = await run_in_threadpool(analytics_service.mark_engaged,
        tracking_code=body.tracking_code,
        path=body.path,
        ip_address=client_ip,
        user_agent=user_agent,
    )

    await tell("recorded" if success else "refused", None if success else message)

    if not success:
        raise HTTPException(status_code=_failure_status(message), detail=message)

    return {"success": True, "message": message}


@router.post("/track-vitals", status_code=status.HTTP_200_OK,
             dependencies=[Depends(check_track_rate_limit), Depends(use_tracking_context)])
def track_vitals(
    request: Request,
    body: WebVitalsRequest,
    analytics_service: AnalyticsService = Depends(get_analytics_service),
):
    """One page load's Core Web Vitals, from the optional vitals script (#228).

    Refused for the reasons a pageview is: Do Not Track, a bot, hosting
    traffic, a website that is not active and verified, one of its own
    rules. What is kept identifies nobody, so it is not counted against the
    monthly limit.
    """
    from app.services import web_vitals
    from app.services.website_lookup import resolve_tracking_code

    db = analytics_service.db
    client_ip = get_client_ip(request)
    if dnt_requested(request):
        return {"success": True, "message": "Tracking skipped (DNT)"}
    if bot_reason(get_user_agent(request)) or hosting_reason(db, body.tracking_code, client_ip):
        return {"success": True, "message": "Tracking skipped (Bot)"}

    website = resolve_tracking_code(db, body.tracking_code)
    if not website or not website.is_active or not website.is_verified:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invalid tracking code")
    rule = block_rules.matching_rule(
        website.block_rules, ip=client_ip, path=body.path,
        hostname=visitor_dimensions.hostname_from_origin(request.headers.get("origin")),
    )
    if rule is not None:
        return {"success": True, "message": BLOCKED_MESSAGE}

    stored = web_vitals.record(
        db, website.id, body.path, body.screen_width, body.lcp, body.inp, body.cls, body.ttfb,
    )
    return {"success": True, "message": "Recorded" if stored else "Nothing to record"}


@router.post("/track-scroll", status_code=status.HTTP_200_OK,
             dependencies=[Depends(check_track_rate_limit), Depends(use_tracking_context)])
async def track_scroll(
    request: Request,
    body: ScrollDepthRequest,
    analytics_service: AnalyticsService = Depends(get_analytics_service),
):
    """Record how far down a visitor read, on a pageview already recorded.

    Not counted against the monthly limit: this completes a visit that was
    counted when the page loaded. Charging for it twice would make a scrolling
    visitor cost more than a bouncing one.

    Answers 200 even when no row matched. The visit may have aged out or
    already hold a deeper value, and neither is worth an error to a browser
    that is in the middle of navigating away, which is the only moment this is
    ever called.
    """
    # The same refusal as /track. The tracker checks DNT before sending this
    # too, but it did not until #106, and a browser running an old cached
    # copy of the script would still send it.
    client_ip = get_client_ip(request)
    user_agent = get_user_agent(request)

    async def tell(outcome, detail=None):
        await _tell_debug_console(
            analytics_service.db, body.tracking_code, "scroll", body.path,
            client_ip, user_agent, outcome, detail, {"depth": body.depth},
        )

    dnt = request.headers.get("DNT") or request.headers.get("dnt")
    if dnt == "1":
        await tell("skipped", "Do Not Track")
        return {"success": True, "message": "Tracking skipped (DNT)"}

    bot = bot_reason(user_agent) or await run_in_threadpool(
        hosting_reason, analytics_service.db, body.tracking_code, client_ip
    )
    if bot:
        await tell("skipped", bot)
        return {"success": True, "message": "Tracking skipped (Bot)"}

    success, message = await run_in_threadpool(analytics_service.complete_scroll_depth,
        tracking_code=body.tracking_code,
        path=body.path,
        depth=body.depth,
        ip_address=client_ip,
        user_agent=user_agent,
    )

    await tell("recorded" if success else "refused", f"Depth {body.depth}%" if success else message)

    if not success:
        raise HTTPException(status_code=_failure_status(message), detail=message)

    return {"success": True, "message": message}


@router.post("/goals", response_model=GoalResponse, status_code=status.HTTP_201_CREATED)
def create_goal(
    goal_data: GoalCreate,
    website_id: int,
    current_user: User = Depends(get_current_user),
    analytics_service: AnalyticsService = Depends(get_analytics_service),
    website_service: WebsiteService = Depends(get_website_service),
    db: Session = Depends(get_db)
) -> GoalResponse:
    """Create a new goal for a website."""
    logger.info(f"Create goal request: website_id={website_id}, name={goal_data.name}")

    from app.services.team_service import require_website_role_or_404
    from app.models.website_member import MemberRole
    require_website_role_or_404(db, current_user.email, website_id, MemberRole.ADMIN)

    # Verify website ownership
    website = website_service.get_website_by_id(website_id, current_user.email)
    if not website:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Website not found or access denied")
    _enforce_token_scope(current_user, website_id)

    # Create goal
    goal = analytics_service.create_goal(
        website_id=website_id,
        name=goal_data.name,
        event_name=goal_data.event_name,
        path_pattern=goal_data.path_pattern,
        value=goal_data.value,
        currency=goal_data.currency,
        event_properties=goal_data.event_properties,
        daily_target=goal_data.daily_target,
    )

    if not goal:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Goal on this page already exists"
                if goal_data.path_pattern is not None
                else "A goal on this event with these properties already exists"
                if goal_data.event_properties
                else "Goal with this event name already exists"
            )
        )

    return GoalResponse.model_validate(goal)


@router.post("/track-event", response_model=GoalConversionResponse, dependencies=[Depends(check_track_rate_limit), Depends(use_tracking_context)])
async def track_event(
    request: Request,
    event_request: GoalConversionRequest,
    analytics_service: AnalyticsService = Depends(get_analytics_service)
) -> GoalConversionResponse:
    """
    Track an event. The same event can be both a Custom Event and a Goal.

    - Properties, when sent, are recorded as a Custom Event.
    - Either way, a Goal matching the event name converts.

    Properties describe the event, so they say nothing about whether a goal
    converted. Sending them used to skip the goal lookup entirely, which meant
    a goal whose event carried properties never recorded a single conversion.
    """
    client_ip = get_client_ip(request)
    user_agent = get_user_agent(request)

    if dnt_requested(request):
        await _tell_debug_console(
            analytics_service.db, event_request.tracking_code, "event", None,
            client_ip, user_agent, "skipped", "Do Not Track",
            {"event_name": event_request.event_name},
        )
        return GoalConversionResponse(success=True, message="Tracking skipped (DNT)")

    bot = bot_reason(user_agent) or await run_in_threadpool(
        hosting_reason, analytics_service.db, event_request.tracking_code, client_ip
    )
    if bot:
        await _tell_debug_console(
            analytics_service.db, event_request.tracking_code, "event", None,
            client_ip, user_agent, "skipped", bot,
            {"event_name": event_request.event_name},
        )
        return GoalConversionResponse(success=True, message="Tracking skipped (Bot)")

    blocked = await run_in_threadpool(blocked_reason,
        analytics_service.db, event_request.tracking_code, client_ip,
        visitor_dimensions.hostname_from_origin(request.headers.get("origin")),
    )
    if blocked:
        await _tell_debug_console(
            analytics_service.db, event_request.tracking_code, "event", None,
            client_ip, user_agent, "skipped", blocked,
            {"event_name": event_request.event_name},
        )
        return GoalConversionResponse(success=True, message=BLOCKED_MESSAGE)

    properties = getattr(event_request, 'properties', None)
    recorded = []

    # Always stored: a goal is something the event may also convert, not a
    # condition for keeping it. An event nobody made a goal for is still data.
    success, message = await run_in_threadpool(analytics_service.record_custom_event,
        tracking_code=event_request.tracking_code,
        event_name=event_request.event_name,
        properties=properties,
        ip_address=client_ip,
        user_agent=user_agent
    )

    # An explicit request to record a custom event, so a failure here is
    # the caller's answer even if the goal below converts.
    if not success:
        raise HTTPException(status_code=_failure_status(message), detail=message)

    recorded.append("custom event")

    goal_success, goal_message = await run_in_threadpool(analytics_service.record_goal_conversion,
        tracking_code=event_request.tracking_code,
        event_name=event_request.event_name,
        ip_address=client_ip,
        user_agent=user_agent,
        properties=properties,
    )

    if goal_success:
        recorded.append("goal conversion")

    await _tell_debug_console(
        analytics_service.db, event_request.tracking_code, "event", None,
        client_ip, user_agent,
        "recorded" if recorded else "refused",
        (
            f"Recorded {' and '.join(recorded)}"
            # The usual reason a goal stays at zero is a name that differs,
            # so say that no goal matched rather than leave it implied.
            + ("" if goal_success else f" (no goal matched: {goal_message})")
        ) if recorded else goal_message,
        {"event_name": event_request.event_name},
    )

    if goal_success:
        await _tell_live_dashboards(
            analytics_service.db, event_request.tracking_code, "conversion",
            event_name=event_request.event_name,
            goal_ids=analytics_service.converted_goal_ids,
        )

    # Most events have no goal behind them, so "Goal not found" is only worth
    # reporting when it means nothing at all was recorded.
    if not recorded:
        raise HTTPException(status_code=_failure_status(goal_message), detail=goal_message)

    return GoalConversionResponse(success=True, message=f"Recorded {' and '.join(recorded)}")


@router.post("/track-ecommerce", response_model=EcommerceEventResponse, status_code=status.HTTP_200_OK, dependencies=[Depends(check_track_rate_limit), Depends(use_tracking_context)])
async def track_ecommerce(
    request: Request,
    event_data: EcommerceEventRequest,
    db: Session = Depends(get_db)
) -> EcommerceEventResponse:
    """Track an e-commerce event (NO authentication required)."""
    user_agent = get_user_agent(request)
    client_ip = get_client_ip(request)

    async def tell(outcome, detail=None):
        await _tell_debug_console(
            db, event_data.tracking_code, "ecommerce", None, client_ip, user_agent,
            outcome, detail, {"event_name": event_data.event_type,
             # Decimal, which JSON cannot carry: left as it is, every
             # ecommerce line would fail to send, silently.
             "revenue": None if event_data.revenue is None else str(event_data.revenue)},
        )

    if dnt_requested(request):
        await tell("skipped", "Do Not Track")
        return EcommerceEventResponse(success=True, message="Tracking skipped (DNT)")

    # Bot filtering
    if is_bot_user_agent(user_agent):
        await tell("skipped", "Bot: known pattern")
        return EcommerceEventResponse(success=True, message="Tracking skipped (Bot)")

    try:
        from user_agents import parse as ua_parse
        ua = ua_parse(user_agent)
        if ua.is_bot:
            await tell("skipped", f"Bot: {ua.browser.family}")
            return EcommerceEventResponse(success=True, message="Tracking skipped (Bot)")
    except Exception:
        pass

    hosting = hosting_reason(db, event_data.tracking_code, client_ip)
    if hosting:
        await tell("skipped", hosting)
        return EcommerceEventResponse(success=True, message="Tracking skipped (Bot)")

    blocked = await run_in_threadpool(blocked_reason,
        db, event_data.tracking_code, client_ip,
        visitor_dimensions.hostname_from_origin(request.headers.get("origin")),
    )
    if blocked:
        await tell("skipped", blocked)
        return EcommerceEventResponse(success=True, message=BLOCKED_MESSAGE)

    ecommerce_service = EcommerceService(db)
    success, message, event_id = await run_in_threadpool(ecommerce_service.record_ecommerce_event,
        tracking_code=event_data.tracking_code,
        event_type=event_data.event_type,
        event_name=event_data.event_name or event_data.event_type,
        ip_address=client_ip,
        user_agent=user_agent,
        transaction_id=event_data.transaction_id,
        revenue=event_data.revenue,
        currency=event_data.currency,
        tax=event_data.tax,
        shipping=event_data.shipping,
        product_id=event_data.product_id,
        product_name=event_data.product_name,
        product_category=event_data.product_category,
        product_brand=event_data.product_brand,
        product_variant=event_data.product_variant,
        quantity=event_data.quantity,
        price=event_data.price,
        properties=event_data.properties,
        utm_source=event_data.utm_source,
        utm_medium=event_data.utm_medium,
        utm_campaign=event_data.utm_campaign,
        utm_content=event_data.utm_content,
        utm_term=event_data.utm_term,
        items=event_data.items,
    )

    await tell("recorded" if success else "refused", message)

    if not success:
        raise HTTPException(status_code=_failure_status(message), detail=message)

    return EcommerceEventResponse(success=True, message=message, event_id=event_id)


@router.get("/goals/{website_id}", response_model=GoalStatsResponse)
def get_goal_stats(
    request: Request,
    website_id: int,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    current_user: User = Depends(get_current_user_or_token),
    analytics_service: AnalyticsService = Depends(get_analytics_service),
    website_service: WebsiteService = Depends(get_website_service)
) -> GoalStatsResponse:
    """Get goal statistics for a website.

    Readable with an API token as well as a session (#112), like /stats and
    /export: a service reporting on a site's behalf needs the conversions, and
    could otherwise only get them by logging in as a person. A token scoped to
    another website gets 404 from _enforce_token_scope below. Creating,
    changing and deleting goals stay session-only.

    Takes the same filter parameters as /stats. The rate is then the share of
    the filtered visitors who converted.
    """
    logger.info(f"Goal stats request: website_id={website_id}")

    # Verify website ownership
    website = website_service.get_website_by_id(website_id, current_user.email)
    if not website:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Website not found or access denied")
    _enforce_token_scope(current_user, website_id)

    # Parse dates or use defaults (last 30 days)
    try:
        start, end = parse_api_window(start_date, end_date, site_timezone(website))
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid date format")

    # Get goal stats
    stats = analytics_service.get_goal_stats(
        website_id, start, end, filters=FilterSet.from_query(request.query_params)
    )
    return GoalStatsResponse(**stats)


@router.put("/goals/{goal_id}", response_model=GoalResponse)
def update_goal(
    goal_id: int,
    goal_data: GoalCreate,
    website_id: int,
    current_user: User = Depends(get_current_user),
    analytics_service: AnalyticsService = Depends(get_analytics_service),
    website_service: WebsiteService = Depends(get_website_service),
    db: Session = Depends(get_db)
) -> GoalResponse:
    """Update an existing goal."""
    from app.models.goal import Goal

    logger.info(f"Update goal request: goal_id={goal_id}, website_id={website_id}")

    from app.services.team_service import require_website_role_or_404
    from app.models.website_member import MemberRole
    require_website_role_or_404(db, current_user.email, website_id, MemberRole.ADMIN)

    # Verify website ownership
    website = website_service.get_website_by_id(website_id, current_user.email)
    if not website:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Website not found or access denied")
    _enforce_token_scope(current_user, website_id)

    # Get the goal
    goal = db.query(Goal).filter(
        Goal.id == goal_id,
        Goal.website_id == website_id
    ).first()

    if not goal:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Goal not found")

    # Check if what the goal counts now conflicts with another goal
    on_page = goal_data.path_pattern is not None
    # What the goal would require of its event after this update: the new
    # requirement when the request names one, else the one it has.
    if on_page:
        properties = None
    elif "event_properties" in goal_data.model_fields_set:
        properties = goal_data.event_properties
    else:
        properties = goal.event_properties
    changed = (
        goal_data.path_pattern != goal.path_pattern
        or goal_data.event_name != goal.event_name
        or (properties or None) != (goal.event_properties or None)
    )
    if changed:
        if on_page:
            existing = db.query(Goal).filter(
                Goal.website_id == website_id,
                Goal.path_pattern == goal_data.path_pattern,
                Goal.id != goal_id,
            ).first()
        else:
            existing = next((
                g for g in db.query(Goal).filter(
                    Goal.website_id == website_id,
                    Goal.event_name == goal_data.event_name,
                    Goal.id != goal_id,
                )
                if (g.event_properties or None) == (properties or None)
            ), None)

        if existing:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "Another goal on this page already exists" if on_page
                    else "Another goal with this event name already exists"
                )
            )

    # Update the goal. What was counted before stays counted: the history is
    # what happened under the old definition, and it is not rewritten.
    goal.name = goal_data.name
    goal.event_name = goal_data.event_name
    goal.path_pattern = goal_data.path_pattern
    goal.event_properties = properties or None
    # Only when the request says something about it: a client that renames a
    # goal through this endpoint, and was written before goals had a value,
    # must not wipe the one somebody set on the goals page.
    if "value" in goal_data.model_fields_set:
        goal.value = goal_data.value
        goal.currency = goal_data.currency
    # The same for the target. A new target may be reached today already,
    # so it is reported afresh.
    if "daily_target" in goal_data.model_fields_set and goal_data.daily_target != goal.daily_target:
        goal.daily_target = goal_data.daily_target
        goal.target_alerted_on = None

    db.commit()
    db.refresh(goal)

    return GoalResponse.model_validate(goal)


@router.delete("/goals/{goal_id}")
def delete_goal(
    goal_id: int,
    website_id: int,
    current_user: User = Depends(get_current_user),
    analytics_service: AnalyticsService = Depends(get_analytics_service),
    website_service: WebsiteService = Depends(get_website_service),
    db: Session = Depends(get_db)
):
    """Delete a goal."""
    from app.services.team_service import require_website_role_or_404
    from app.models.website_member import MemberRole
    require_website_role_or_404(db, current_user.email, website_id, MemberRole.ADMIN)
    # Verify website ownership
    website = website_service.get_website_by_id(website_id, current_user.email)
    if not website:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Website not found or access denied")
    _enforce_token_scope(current_user, website_id)

    success = analytics_service.delete_goal(goal_id, website_id)
    if not success:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Goal not found")

    return {"success": True, "message": "Goal deleted"}


# ============================================
# DATA EXPORT ENDPOINTS
# ============================================

#: What ?kind= may ask for. Pageviews when it says nothing, as before.
EXPORT_KINDS = "^(pageviews|events|conversions|ecommerce)$"


def _export_window(website_id, start_date, end_date, current_user, website_service):
    website = website_service.get_website_by_id(website_id, current_user.email)
    if not website:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Website not found or access denied")
    _enforce_token_scope(current_user, website_id)
    try:
        return parse_api_window(start_date, end_date, site_timezone(website))
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid date format")


@router.get("/export/{website_id}/csv")
def export_csv(
    website_id: int,
    authorization: Optional[str] = Header(None),
    x_api_token: Optional[str] = Header(None),
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    kind: str = Query("pageviews", pattern=EXPORT_KINDS,
                      description="pageviews, events, conversions or ecommerce"),
    current_user: User = Depends(get_current_user_or_token),
    website_service: WebsiteService = Depends(get_website_service),
    db: Session = Depends(get_db)
):
    """Every row of one kind in the period as CSV, newest first (#226).

    Streamed in batches, with no cap: it used to stop at 10,000 pageviews.
    The session stays open until the last row is written, which FastAPI
    guarantees for a dependency with yield and a streaming response.
    """
    from fastapi.responses import StreamingResponse
    from app.services import raw_export

    logger.info(f"CSV export request: website_id={website_id}, kind={kind}")
    start, end = _export_window(website_id, start_date, end_date, current_user, website_service)
    chosen = raw_export.KINDS[kind]
    stem = "analytics" if kind == "pageviews" else kind
    filename = f"{stem}_{website_id}_{start.strftime('%Y%m%d')}_{end.strftime('%Y%m%d')}.csv"

    return StreamingResponse(
        raw_export.csv_chunks(db, chosen, website_id, start, end),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )


@router.get("/export/{website_id}/json")
def export_json(
    website_id: int,
    authorization: Optional[str] = Header(None),
    x_api_token: Optional[str] = Header(None),
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    kind: str = Query("pageviews", pattern=EXPORT_KINDS,
                      description="pageviews, events, conversions or ecommerce"),
    current_user: User = Depends(get_current_user_or_token),
    website_service: WebsiteService = Depends(get_website_service),
    db: Session = Depends(get_db)
):
    """Every row of one kind in the period as JSON, newest first (#226).

    The same document as before for pageviews, total_pageviews and the
    pageviews list, plus `kind` and `total`; streamed, with no cap.
    """
    from fastapi.responses import StreamingResponse
    from app.services import raw_export

    logger.info(f"JSON export request: website_id={website_id}, kind={kind}")
    start, end = _export_window(website_id, start_date, end_date, current_user, website_service)
    chosen = raw_export.KINDS[kind]
    total = raw_export.count(db, chosen, website_id, start, end)
    stem = "analytics" if kind == "pageviews" else kind
    filename = f"{stem}_{website_id}_{start.strftime('%Y%m%d')}_{end.strftime('%Y%m%d')}.json"

    return StreamingResponse(
        raw_export.json_chunks(db, chosen, website_id, start, end, total),
        media_type="application/json",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )


# ============================================
# API TOKEN ENDPOINTS
# ============================================

def get_token_service(db: Session = Depends(get_db)) -> TokenService:
    """Dependency to get TokenService instance."""
    return TokenService(db)


@router.post("/tokens", response_model=ApiTokenResponse, status_code=status.HTTP_201_CREATED)
def create_api_token(
    token_data: ApiTokenCreate,
    website_id: int,
    current_user: User = Depends(get_current_user),
    token_service: TokenService = Depends(get_token_service),
    db: Session = Depends(get_db)
) -> ApiTokenResponse:
    """Create a new API token for a website. Requires OWNER role (tokens mint credentials)."""
    logger.info(f"Create API token request: website_id={website_id}, name={token_data.name}")

    # API tokens authenticate as the website owner, so only the owner may mint them
    team_service = TeamService(db)
    role = team_service.check_website_access(current_user.email, website_id)
    if not role or role != MemberRole.OWNER:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You need owner access to create API tokens"
        )

    # Create token
    result = token_service.create_token(
        website_id, token_data.name, token_data.scope, expires_in_days=token_data.expires_in_days
    )
    if not result:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to create token")

    api_token, raw_token = result

    # Return with token value (only shown once)
    response = ApiTokenResponse.model_validate(api_token)
    response.token = raw_token
    return response


@router.get("/tokens/{website_id}", response_model=list[ApiTokenListItem])
def list_api_tokens(
    website_id: int,
    current_user: User = Depends(get_current_user),
    token_service: TokenService = Depends(get_token_service),
    db: Session = Depends(get_db)
) -> list[ApiTokenListItem]:
    """List all API tokens for a website. Any active member may list tokens."""
    # Verify website access (any active member/role)
    team_service = TeamService(db)
    role = team_service.check_website_access(current_user.email, website_id)
    if not role:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Website not found or access denied")

    tokens = token_service.get_website_tokens(website_id)
    return [ApiTokenListItem.model_validate(t) for t in tokens]


@router.delete("/tokens/{token_id}")
def delete_api_token(
    token_id: int,
    website_id: int,
    current_user: User = Depends(get_current_user),
    token_service: TokenService = Depends(get_token_service),
    db: Session = Depends(get_db)
):
    """Delete an API token. Requires OWNER role (tokens mint credentials)."""
    # API tokens authenticate as the website owner, so only the owner may revoke them
    team_service = TeamService(db)
    role = team_service.check_website_access(current_user.email, website_id)
    if not role or role != MemberRole.OWNER:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You need owner access to delete API tokens"
        )

    success = token_service.delete_token(token_id, website_id)
    if not success:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Token not found")

    return {"success": True, "message": "Token deleted"}


# ============================================
# ALERT SETTINGS ENDPOINTS
# ============================================

def get_alert_service(db: Session = Depends(get_db)) -> AlertService:
    """Dependency to get AlertService instance."""
    return AlertService(db)


@router.get("/alerts/{website_id}", response_model=AlertSettingsResponse)
def get_alert_settings(
    website_id: int,
    current_user: User = Depends(get_current_user),
    alert_service: AlertService = Depends(get_alert_service),
    website_service: WebsiteService = Depends(get_website_service)
) -> AlertSettingsResponse:
    """Get alert settings for a website."""
    # Verify website ownership
    website = website_service.get_website_by_id(website_id, current_user.email)
    if not website:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Website not found or access denied")
    _enforce_token_scope(current_user, website_id)

    settings = alert_service.get_or_create_settings(website_id, current_user.email)
    return AlertSettingsResponse.model_validate(settings)


@router.put("/alerts/{website_id}", response_model=AlertSettingsResponse)
def update_alert_settings(
    website_id: int,
    settings_data: AlertSettingsUpdate,
    current_user: User = Depends(get_current_user),
    alert_service: AlertService = Depends(get_alert_service),
    db: Session = Depends(get_db)
) -> AlertSettingsResponse:
    """Update alert settings for a website. Requires admin or owner role."""
    # Mutating action: require admin or owner (viewers must not change settings)
    team_service = TeamService(db)
    role = team_service.check_website_access(current_user.email, website_id)
    if not role or role not in [MemberRole.OWNER, MemberRole.ADMIN]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You need admin or owner access to update alert settings"
        )

    settings = alert_service.update_settings(
        website_id,
        settings_data.spike_threshold,
        settings_data.email_enabled,
        drop_enabled=settings_data.drop_enabled,
        goal_quiet_enabled=settings_data.goal_quiet_enabled,
        anomaly_enabled=settings_data.anomaly_enabled,
        webhook_url=settings_data.webhook_url,
        change_webhook=settings_data.webhook_url is not None,
    )

    if not settings:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Settings not found")

    return AlertSettingsResponse.model_validate(settings)


#: Test alerts one account may send per minute. Each is a request this server
#: makes to an address somebody typed.
WEBHOOK_TESTS_PER_MINUTE = 5


@router.post("/alerts/{website_id}/test-webhook")
def test_alert_webhook(
    website_id: int,
    body: WebhookTestRequest,
    current_user: User = Depends(get_current_user),
    alert_service: AlertService = Depends(get_alert_service),
    website_service: WebsiteService = Depends(get_website_service),
    db: Session = Depends(get_db),
):
    """Post a test alert to an address, so the owner sees it arrive before
    relying on it. Admin or owner. Answers 200 either way, with whether it
    was delivered and what the address said."""
    role = TeamService(db).check_website_access(current_user.email, website_id)
    if not role or role not in [MemberRole.OWNER, MemberRole.ADMIN]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You need admin or owner access to test a webhook"
        )
    website = website_service.get_website_by_id(website_id, current_user.email)
    if not website:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Website not found or access denied")

    from app.middleware.rate_limit import rate_limiter

    if rate_limiter.is_rate_limited(
        f"webhook-test:{current_user.email}", limit=WEBHOOK_TESTS_PER_MINUTE, window_seconds=60
    ):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="That is a lot of tests. Try again in a minute.",
        )

    delivered, detail = alert_service.send_test_webhook(website_id, website.name, body.webhook_url)
    return {"delivered": delivered, "detail": detail}


# ============================================
# CUSTOM EVENTS ENDPOINTS
# ============================================

@router.get("/custom-events/{website_id}", response_model=CustomEventsSummary)
def get_custom_events_summary(
    request: Request,
    website_id: int,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    analytics_service: AnalyticsService = Depends(get_analytics_service),
    website_service: WebsiteService = Depends(get_website_service)
) -> CustomEventsSummary:
    """Get custom events summary for a website.

    Takes the same filter parameters as /stats: the events are then those of
    visitors with a matching pageview in the range.
    """
    logger.info(f"Custom events summary request: website_id={website_id}")

    # Verify website ownership
    website = website_service.get_website_by_id(website_id, current_user.email)
    if not website:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Website not found or access denied")
    _enforce_token_scope(current_user, website_id)

    # Parse dates or use defaults (last 30 days)
    try:
        start, end = parse_api_window(start_date, end_date, site_timezone(website))
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid date format")

    # Get custom events summary
    summary = analytics_service.get_custom_events_summary(
        website_id, start, end, filters=FilterSet.from_query(request.query_params)
    )
    return CustomEventsSummary(**summary)


@router.get("/custom-events/{website_id}/{event_name}", response_model=CustomEventDetail)
def get_event_details(
    request: Request,
    website_id: int,
    event_name: str,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    analytics_service: AnalyticsService = Depends(get_analytics_service),
    website_service: WebsiteService = Depends(get_website_service)
) -> CustomEventDetail:
    """Get detailed information for a specific custom event.

    Takes the same filter parameters as /stats.
    """
    logger.info(f"Event details request: website_id={website_id}, event={event_name}")

    # Verify website ownership
    website = website_service.get_website_by_id(website_id, current_user.email)
    if not website:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Website not found or access denied")
    _enforce_token_scope(current_user, website_id)

    # Parse dates or use defaults (last 30 days)
    try:
        start, end = parse_api_window(start_date, end_date, site_timezone(website))
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid date format")

    # Get event details
    details = analytics_service.get_event_details(
        website_id, event_name, start, end,
        filters=FilterSet.from_query(request.query_params)
    )
    return CustomEventDetail(**details)


# ============================================
# CUSTOM PROPERTIES ENDPOINTS
# ============================================

@router.get("/properties/{website_id}")
def get_available_properties(
    website_id: int,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    analytics_service: AnalyticsService = Depends(get_analytics_service),
    website_service: WebsiteService = Depends(get_website_service)
):
    """Get all available custom property keys and values for filtering."""
    logger.info(f"Available properties request: website_id={website_id}")

    # Verify website ownership
    website = website_service.get_website_by_id(website_id, current_user.email)
    if not website:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Website not found or access denied")
    _enforce_token_scope(current_user, website_id)

    # Parse dates or use defaults (last 30 days)
    try:
        start, end = parse_api_window(start_date, end_date, site_timezone(website))
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid date format")

    # Get available properties
    properties = analytics_service.get_available_properties(website_id, start, end)
    return properties
