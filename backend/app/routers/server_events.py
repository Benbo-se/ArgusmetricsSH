"""The event API for servers (#211).

POST /api/v1/analytics/events

The browser endpoints take the visitor from the request itself: whoever
connects is the visitor. A server reporting on a visitor's behalf is not the
visitor, so here the address and user agent come in the body, and the request
is authenticated with a token minted for exactly this, since without one
anybody could write any visitor into any website.

What it is for:

  - an order, a signup or a payment that is only certain on the server, sent
    with the visitor's address and user agent so that it lands on the same
    daily visitor as the pageviews the browser sent, and a campaign filter
    finds it;
  - the same from a payment provider's webhook, where there is no visitor to
    describe. The event is recorded and counted, as its own anonymous
    visitor;
  - pageviews for a site that sends none from the browser.

The address and user agent get the treatment a browser's own get, by the
same code: a hash that changes every day, a country, a browser family, and
then they are gone. The bot and hosting-provider checks apply to them as
well. A caller that sends its own user agent in place of the visitor's is
told its events were skipped as a bot's, which is the truth.

Unlike the browser endpoints this one says what happened to each event and
why. The caller is the website's own server, holding the website's own
token, so there is no crawler to keep guessing.
"""
from starlette.concurrency import run_in_threadpool
import logging
import secrets
from typing import Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.database import get_db, set_rls_context
from app.routers import analytics as tracking
from app.schemas.server_events import (
    ServerEvent,
    ServerEventResult,
    ServerEventsRequest,
    ServerEventsResponse,
)
from app.services.analytics_service import AnalyticsService
from app.services.ecommerce_service import EcommerceService
from app.services.token_service import TokenService
from app.services.website_lookup import resolve_event_token
from app.utils.network import get_client_ip

logger = logging.getLogger(__name__)

router = APIRouter()

#: Requests per minute from one address, counted before the token is looked
#: at, so guessing tokens is throttled as hard as using one. With a hundred
#: events to a request this is far more than a busy shop sends.
RATE_LIMIT_PER_MINUTE = 600

RECORDED, SKIPPED, REFUSED = "recorded", "skipped", "refused"


def _presented_token(request: Request) -> Optional[str]:
    """The token a caller sent, from either header it may use."""
    authorization = request.headers.get("Authorization", "")
    scheme, _, value = authorization.partition(" ")
    if scheme.lower() == "bearer" and value.strip():
        return value.strip()
    return request.headers.get("X-API-Token") or None


def authenticate_events_token(request: Request, db: Session = Depends(get_db)) -> str:
    """Authenticate the request and say which website it writes to.

    Leaves the session in the tracking context, the one the browser
    endpoints run in: allowed to insert events, never to read a customer's
    data. The token buys nothing more than a browser has, except the right
    to say who the visitor was.
    """
    from app.middleware.rate_limit import rate_limiter

    if rate_limiter.is_rate_limited(
        f"events:{get_client_ip(request)}", limit=RATE_LIMIT_PER_MINUTE, window_seconds=60
    ):
        raise HTTPException(status_code=429, detail="Rate limit exceeded")

    token = _presented_token(request)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="An events token is required: Authorization: Bearer <token>",
        )

    website = resolve_event_token(db, TokenService.hash_token(token))
    # Keeps the note that the token was used, whatever becomes of the events.
    db.commit()
    if website is None:
        # One answer for a token that does not exist, one that only reads and
        # one whose website is switched off.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not a valid events token",
        )

    set_rls_context(db, context="tracking")
    return website.tracking_code


async def _record(
    db: Session, tracking_code: str, event: ServerEvent
) -> Tuple[str, Optional[str]]:
    """Record one event. Returns what happened and, when it helps, why."""
    ip = event.ip or ""
    user_agent = event.user_agent or ""

    if user_agent:
        bot = tracking.bot_reason(user_agent)
        if bot:
            return SKIPPED, bot

    # Without a visitor the event still happened and is still counted, as a
    # visitor of its own that nothing else will ever match. Random rather
    # than derived from anything in the event: it must not be possible to
    # work back from the hash to an order number.
    visitor_hash = None if ip else secrets.token_hex(32)

    if event.type == "pageview":
        analytics_service = AnalyticsService(db)
        success, message = await run_in_threadpool(analytics_service.record_pageview,
            tracking_code=tracking_code,
            path=event.path,
            referrer=event.referrer,
            screen_width=event.screen_width,
            ip_address=ip,
            user_agent=user_agent,
            utm_source=event.utm_source,
            utm_medium=event.utm_medium,
            utm_campaign=event.utm_campaign,
            utm_content=event.utm_content,
            utm_term=event.utm_term,
            screen_height=event.screen_height,
            properties=event.properties,
            language=event.language,
            hostname=event.hostname,
        )
        if not success:
            return REFUSED, message
        if analytics_service.last_pageview_blocked:
            return SKIPPED, analytics_service.last_pageview_blocked
        if analytics_service.last_pageview_kept_out:
            return RECORDED, f"{tracking.HOSTING_DETAIL}: stored, not counted"
        await tracking._tell_live_dashboards(db, tracking_code, "pageview", path=event.path)
        return RECORDED, None

    if ip:
        hosting = tracking.hosting_reason(db, tracking_code, ip)
        if hosting:
            return SKIPPED, hosting
        blocked = tracking.blocked_reason(db, tracking_code, ip)
        if blocked:
            return SKIPPED, blocked

    if event.type == "event":
        analytics_service = AnalyticsService(db)
        success, message = await run_in_threadpool(analytics_service.record_custom_event,
            tracking_code=tracking_code,
            event_name=event.name,
            properties=event.properties,
            ip_address=ip,
            user_agent=user_agent,
            visitor_hash=visitor_hash,
        )
        if not success:
            return REFUSED, message

        converted, _ = await run_in_threadpool(analytics_service.record_goal_conversion,
            tracking_code=tracking_code,
            event_name=event.name,
            ip_address=ip,
            user_agent=user_agent,
            visitor_hash=visitor_hash,
            properties=event.properties,
        )
        if converted:
            await tracking._tell_live_dashboards(
                db, tracking_code, "conversion", event_name=event.name,
                goal_ids=analytics_service.converted_goal_ids,
            )
            return RECORDED, "Recorded custom event and goal conversion"
        return RECORDED, "Recorded custom event"

    shop = event.as_ecommerce()
    success, message, _ = await run_in_threadpool(EcommerceService(db).record_ecommerce_event,
        tracking_code=tracking_code,
        event_type=shop.event_type,
        event_name=shop.event_name or shop.event_type,
        ip_address=ip,
        user_agent=user_agent,
        transaction_id=shop.transaction_id,
        revenue=shop.revenue,
        currency=shop.currency,
        tax=shop.tax,
        shipping=shop.shipping,
        product_id=shop.product_id,
        product_name=shop.product_name,
        product_category=shop.product_category,
        product_brand=shop.product_brand,
        product_variant=shop.product_variant,
        quantity=shop.quantity,
        price=shop.price,
        properties=shop.properties,
        utm_source=shop.utm_source,
        utm_medium=shop.utm_medium,
        utm_campaign=shop.utm_campaign,
        utm_content=shop.utm_content,
        utm_term=shop.utm_term,
        visitor_hash=visitor_hash,
        items=shop.items,
    )
    if not success:
        return REFUSED, message
    return RECORDED, None if message == "E-commerce event recorded" else message


@router.post("/events", response_model=ServerEventsResponse)
async def receive_events(
    request: Request,
    body: ServerEventsRequest,
    tracking_code: str = Depends(authenticate_events_token),
    db: Session = Depends(get_db),
) -> ServerEventsResponse:
    """Record a batch of events sent by a website's own server.

    Answers 200 with one result per event, in the order sent, whenever the
    token is good and the body is well formed. An event that was not recorded
    says why; the others in the batch are not held back by it.
    """
    results = []
    for event in body.events:
        try:
            outcome, detail = await _record(db, tracking_code, event)
        except Exception as e:  # noqa: BLE001
            # One event must not take the rest of the batch with it.
            db.rollback()
            logger.error(f"Server event failed: {e}", exc_info=True)
            outcome, detail = REFUSED, "Failed to record event"

        results.append(ServerEventResult(status=outcome, detail=detail))

        kind = {"event": "event", "ecommerce": "ecommerce"}.get(event.type, "pageview")
        await tracking._tell_debug_console(
            db, tracking_code, kind, event.path, event.ip or "", event.user_agent or "",
            outcome, detail,
            {
                "via": "server API",
                **({"event_name": event.name or event.event_type}
                   if event.type != "pageview" else {}),
            },
        )

    return ServerEventsResponse(
        recorded=sum(r.status == RECORDED for r in results),
        skipped=sum(r.status == SKIPPED for r in results),
        refused=sum(r.status == REFUSED for r in results),
        results=results,
    )
