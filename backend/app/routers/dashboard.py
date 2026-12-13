"""
Dashboard router for rendering HTML pages with Jinja2 templates.

Provides endpoints for:
- GET / - Root redirect to dashboard or login
- GET /login - Login page
- GET /verify - Email verification page
- GET /dashboard - Dashboard index (list websites)
- GET /dashboard/website/{id} - Website analytics dashboard
- GET /dashboard/website/{id}/settings - Website settings
- GET /dashboard/website/{id}/live - Live visitors count (HTMX partial)
- GET /dashboard/website/{id}/live-list - Live visitors list (HTMX partial)
"""
import logging
import re
from typing import Optional
from urllib.parse import parse_qsl, quote, urlencode
from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, Depends, Request, HTTPException, status, Form
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from app.utils.network import get_client_ip
from app.database import get_db, set_rls_context
from app.services.analytics_service import AnalyticsService
from app.services.website_service import WebsiteService
from app.services.usage_service import get_usage
from app.services import visitor_dimensions
from app.services.filters import DIMENSIONS, OPERATORS, FilterSet
from app.services.country_names import country_name
from app.services.site_activity import goal_activity, recent_activity
from app.services.goals_service import goal_names
from app.services.annotations_service import annotations_in_window
from app.models.annotation import MAX_NOTE_LENGTH
from app.models.user import User
from app.routers.auth import get_current_user
from app.utils.date_helpers import (
    DEFAULT_TIMEZONE, RANGE_LABELS, compare_mode, is_valid_timezone, local_date,
    parse_date_range, resolve_range, site_timezone, timezone_choices,
)
from app.config import settings

from app.utils.security import mask_email
logger = logging.getLogger(__name__)

# Create router
router = APIRouter()

# Initialize Jinja2 templates
import os
templates_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "templates")
templates = Jinja2Templates(directory=templates_dir)


def _stats_unavailable() -> HTMLResponse:
    """What an auto-refreshing partial answers when its query failed.

    A 503 rather than a fragment of zeros: htmx does not swap an error status,
    so the last good numbers stay on screen and the responseError handler tells
    the reader something went wrong.
    """
    return HTMLResponse(
        '<p class="text-sm text-red-700">Statistics could not be loaded.</p>',
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
    )
# base.html builds canonical/og URLs from the instance's own BASE_URL
templates.env.globals["base_url"] = settings.BASE_URL.rstrip("/")
def _country_lookup_available() -> bool:
    """Whether country lookup can work at all, from either source.

    An mmdb file if the operator configured one, otherwise the table built
    from the registries. A callable rather than a value so it is read per
    request: adding the file or running the refresh takes effect immediately,
    and the empty state stops lying the moment it does.
    """
    if settings.geoip_available:
        return True

    from app.database import SessionLocal
    from app.services import ip_country_service

    session = SessionLocal()
    try:
        return ip_country_service.is_populated(session)
    finally:
        session.close()


templates.env.globals["geoip_available"] = _country_lookup_available


def _filter_context(filters: FilterSet, names: Optional[dict] = None) -> dict:
    """What the analytics page needs to show its filters and to offer new ones.

    The filters themselves are read from the request with
    FilterSet.from_query rather than declared one by one on each route: the
    list of dimensions and operators lives in app/services/filters.py, and a
    route that named them would be a second copy of it.
    """
    suffixes = {operator: suffix for operator, (suffix, _) in OPERATORS.items()}
    return {
        "filters": filters,
        # The goals filtered on, by id, for their chips (goal_names).
        "goal_names": names or {},
        # Which dimensions are filtered, for the tab that holds their list.
        "active_filters": filters.dimensions(),
        # Ready for a URL: the ten-second refresh and the export ask for the
        # same filtered numbers as the page they sit on.
        "filter_query": filters.query_string(),
        "filter_dimensions": list(DIMENSIONS.values()),
        "filter_operators": [(name, label) for name, (_, label) in OPERATORS.items()],
        # For the page's script: the active filters by query parameter, every
        # parameter a filter can be written as, and which operators go with
        # which dimension.
        "filter_state": {
            "active": {
                **{f.key: f.value for f in filters.filters},
                "properties": filters.properties,
            },
            "keys": [
                dimension.name + suffixes[operator]
                for dimension in DIMENSIONS.values()
                for operator in dimension.operators
            ],
            "suffixes": suffixes,
            "operators": {
                dimension.name: list(dimension.operators)
                for dimension in DIMENSIONS.values()
            },
        },
    }

# Stylesheets and scripts carry a hash of their own contents, so nginx can
# cache them forever without a fix being unable to reach anyone. See
# app/static_files.py. Deliberately not used for tracker.min.js.
from app.static_files import static_url

templates.env.globals["static_url"] = static_url

# Whether an account can be created at all. The login page used to offer a
# link that redirected straight back to itself.
templates.env.globals["registration_open"] = lambda: settings.ENABLE_REGISTRATION

# Add custom Jinja2 filters
def format_number(value):
    """Format number with thousands separator"""
    try:
        return "{:,}".format(int(value))
    except (ValueError, TypeError):
        return value

def country_flag(country_code):
    """Convert country code to flag emoji"""
    if not country_code or len(country_code) != 2:
        return "🌍"

    # Convert country code to flag emoji
    code_points = [127397 + ord(char) for char in country_code.upper()]
    return ''.join(chr(cp) for cp in code_points)

def format_duration(seconds):
    """Seconds as a duration someone can read at a glance.

    Under a minute stays in seconds, because "0m 43s" is harder to read than
    "43s". Above an hour drops the seconds, because nobody comparing two
    session lengths of over an hour cares about the last one.
    """
    try:
        total = int(seconds or 0)
    except (ValueError, TypeError):
        return "0s"

    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m {total % 60}s"
    return f"{total // 3600}h {(total % 3600) // 60}m"

templates.env.filters['format_number'] = format_number
templates.env.filters['country_flag'] = country_flag
templates.env.filters['country_name'] = country_name


def _is_web_address(value) -> bool:
    """Whether a value from a visitor's browser may become a link.

    Outbound links and downloads are reported by the tracker, so the address
    is whatever was sent. Only http and https are addresses to follow; any
    other scheme is shown as text.
    """
    return isinstance(value, str) and value[:8].lower().startswith(("http://", "https://"))


templates.env.tests['web_address'] = _is_web_address


def referrer_name(referrer):
    """A referrer as host and path: "google.com", "reddit.com/r/coffee".

    The same reading as referrerName in alpine-components.js, which names the
    rows of the referrer list; this one names the chip of an active referrer
    filter, which the server renders. Anything that is not a web address is
    returned as it was stored.
    """
    raw = str(referrer or "").strip()
    match = re.match(r"https?://([^/?#]+)([^?#]*)", raw, re.I)
    if not match:
        return raw
    host = re.sub(r":\d+$", "", re.sub(r"^www\.", "", match.group(1).lower()))
    return host + match.group(2).rstrip("/")


templates.env.filters['referrer_name'] = referrer_name
templates.env.filters['format_duration'] = format_duration


def _format_time_ago(timestamp: str) -> str:
    """Format an ISO timestamp as a human 'time ago' string (e.g. '5s ago')."""
    try:
        ts = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
        seconds_ago = int((datetime.utcnow() - ts.replace(tzinfo=None)).total_seconds())

        if seconds_ago < 60:
            return f"{seconds_ago}s ago"
        elif seconds_ago < 3600:
            return f"{seconds_ago // 60}m ago"
        else:
            return f"{seconds_ago // 3600}h ago"
    except Exception:
        return "just now"


# --- Public dashboard password protection (H8) ---------------------------------
# A signed (HMAC) cookie is issued ONLY after PasswordService.verify_password
# succeeds for the share_token; the data route requires this cookie when the
# website has public_password_enabled.
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

# Cookie is valid for 12 hours.
PUBLIC_DASHBOARD_COOKIE_MAX_AGE = 12 * 60 * 60


def _public_dashboard_serializer() -> URLSafeTimedSerializer:
    """Serializer for signing public-dashboard access cookies."""
    return URLSafeTimedSerializer(settings.SECRET_KEY, salt="public-dashboard")


def _public_cookie_name(share_token: str) -> str:
    """Per-dashboard cookie name so one unlock doesn't unlock others."""
    return "pub_dash_access"


def _public_pw_state(website) -> str:
    """Fingerprint of the current password protection: baked into the signed
    cookie so changing/removing the password invalidates outstanding unlocks."""
    import hashlib
    raw = website.public_password_hash or "no-password"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _has_valid_public_cookie(request: Request, website, share_token: str) -> bool:
    """Return True if the request carries a valid, unexpired signed access cookie
    for this share token AND the website's current password state.

    The token is passed in rather than read off the website, mirroring how the
    cookie is set. The website object here comes from a SECURITY DEFINER
    lookup that deliberately returns only what an anonymous viewer may see,
    and the token is not part of that: the caller already has it, since it is
    in the URL they opened.
    """
    raw = request.cookies.get(_public_cookie_name(share_token))
    if not raw:
        return False
    try:
        data = _public_dashboard_serializer().loads(
            raw, max_age=PUBLIC_DASHBOARD_COOKIE_MAX_AGE
        )
    except (BadSignature, SignatureExpired):
        return False
    expected = {"t": share_token, "p": _public_pw_state(website)}
    return data == expected


def _public_timezone(db: Session, website_id: int) -> str:
    """The time zone of a publicly shared website.

    The share token resolver hands back six fields and the zone is not one of
    them. Once the request is pinned to the website the public read policy
    allows this one row, so the zone is read the ordinary way.
    """
    from app.models.website import Website
    name = db.query(Website.timezone).filter(Website.id == website_id).scalar()
    return name if is_valid_timezone(name) else DEFAULT_TIMEZONE


def _range_context(window, mode: Optional[str] = None) -> dict:
    """What a template needs to show a chosen range and to ask for it again."""
    from urllib.parse import urlencode
    return {
        "selected_range": window.key,
        "range_label": window.label,
        # Ready for a URL, so a link or a refresh carries a custom range's
        # dates and not only the word "custom".
        "range_query": urlencode(window.params),
        # The dates the range covers in the website's zone, which is what the
        # two date fields start out showing.
        "range_start": local_date(window.start, window.tz).isoformat(),
        "range_end": local_date(window.end, window.tz).isoformat(),
        "site_today": local_date(datetime.now(timezone.utc), window.tz).isoformat(),
        "range_timezone": window.tz,
        "compare_enabled": bool(mode),
        "compare_mode": mode or "",
    }


def get_analytics_service(db: Session = Depends(get_db)) -> AnalyticsService:
    """Dependency to get AnalyticsService instance."""
    return AnalyticsService(db)


def get_website_service(db: Session = Depends(get_db)) -> WebsiteService:
    """Dependency to get WebsiteService instance."""
    return WebsiteService(db)


def get_current_user_optional(
    request: Request,
    db: Session = Depends(get_db)
) -> Optional[User]:
    """Get current user without raising exception if not authenticated."""
    try:
        from app.routers.auth import get_current_user as _get_current_user
        from app.services.auth_service import AuthService

        # Try to get token from cookie
        session_token = request.cookies.get("session_token")
        if not session_token:
            return None

        auth_service = AuthService(db)
        user = auth_service.validate_session(session_token)
        return user
    except Exception:
        return None


@router.get("/", response_class=RedirectResponse)
def root():
    """In production nginx serves the marketing site at /; a bare backend
    instance sends visitors to the login page instead."""
    return RedirectResponse(url="/login", status_code=302)


@router.post("/logout", response_class=RedirectResponse)
def logout(request: Request, db: Session = Depends(get_db)):
    """Log out user: delete session, clear cookie, redirect to login.

    POST-only: a GET with side effects is CSRF-able even with SameSite=Lax
    (top-level navigations send the cookie), letting any site force-logout
    visitors. The navbar submits a small form."""
    from app.services.auth_service import AuthService
    session_token = request.cookies.get("session_token")
    if session_token:
        auth_service = AuthService(db)
        auth_service.logout_user(session_token)
    response = RedirectResponse(url="/login", status_code=303)
    response.delete_cookie("session_token")
    return response


@router.get("/logout", response_class=RedirectResponse)
def logout_get():
    """Legacy GET /logout: no side effects (see POST above); just go to login."""
    return RedirectResponse(url="/login", status_code=302)


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    """Render login page."""
    return templates.TemplateResponse(request, "auth/login.html", {
        "current_user": None
    })


def require_admin(current_user: User = Depends(get_current_user)) -> User:
    """Let an administrator through, and tell everyone else there is no page.

    404 rather than 403. A 403 confirms the page exists and that the account
    is simply not allowed to see it, which is a fact worth not handing out on
    an instance where the administrator is one named person.
    """
    if current_user.email.lower() not in settings.admin_emails:
        logger.warning(
            f"Admin page refused for {mask_email(current_user.email)}"
        )
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return current_user


def _render_admin(request: Request, current_user: User, db: Session, **extra):
    from sqlalchemy import text
    from app.services import account_invites

    set_rls_context(db, context="user", user_email=current_user.email)
    entries = db.execute(
        text(
            "SELECT email, source, created_at, notified_at "
            "  FROM waitlist ORDER BY created_at DESC"
        )
    ).all()
    invites = account_invites.pending(db)

    return templates.TemplateResponse(request, "dashboard/admin.html", {
        "current_user": current_user,
        "entries": entries,
        "waiting": sum(1 for e in entries if e.notified_at is None),
        "invites": invites,
        "invited_addresses": {i.email for i in invites},
        "now": datetime.now(timezone.utc),
        "invite_days": account_invites.INVITE_DAYS,
        **extra,
    })


@router.get("/dashboard/admin", response_class=HTMLResponse)
def admin_page(
    request: Request,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """The instance, rather than one website in it: the waiting list, and
    the people invited to an account of their own."""
    return _render_admin(request, current_user, db)


@router.post("/dashboard/admin/invites", response_class=HTMLResponse)
def admin_invite(
    request: Request,
    email: str = Form(...),
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Invite one person to an account of their own, with signup closed.

    The page answers with the link as well as sending it, so the operator
    can pass it on directly when the email does not arrive or was never
    configured. It is shown once, to the operator who made it, and stored
    nowhere but as a hash.
    """
    return _render_admin(request, current_user, db, **_send_invite(db, current_user, email))


@router.post("/dashboard/admin/waitlist/invite", response_class=HTMLResponse)
def admin_invite_from_waitlist(
    request: Request,
    email: str = Form(...),
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Let someone on the waiting list in: the same invitation as above, and
    the entry marked as told, so the list shows who is still waiting and the
    nightly cleanup removes the address a month later."""
    from sqlalchemy import text

    result = _send_invite(db, current_user, email)
    if "join_url" in result:
        set_rls_context(db, context="job")
        db.execute(
            text("UPDATE waitlist SET notified_at = now() "
                 "WHERE email = :e AND notified_at IS NULL"),
            {"e": result["invited"]},
        )
        db.commit()
    return _render_admin(request, current_user, db, **result)


def _send_invite(db: Session, current_user: User, email: str) -> dict:
    """Create an account invitation and email it. What the admin page shows
    about it: the link and whether the email went, or why it was refused."""
    from app.services import account_invites
    from app.services.email_service import email_service

    try:
        token = account_invites.create(db, email, current_user.email)
    except ValueError as e:
        return {"invite_error": str(e)}

    join_url = f"{settings.BASE_URL}/join/{token}"
    invited = email.strip().lower()
    sent = email_service.send_account_invitation(
        to=invited, invited_by=current_user.email, join_url=join_url,
        days=account_invites.INVITE_DAYS,
    )
    return {"invited": invited, "invite_sent": sent, "join_url": join_url}


@router.post("/dashboard/admin/invites/revoke", response_class=RedirectResponse)
def admin_revoke_invite(
    invitation_id: int = Form(...),
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    from app.services import account_invites

    account_invites.revoke(db, invitation_id)
    return RedirectResponse(url="/dashboard/admin", status_code=303)


@router.get("/join/{token}", response_class=HTMLResponse)
def join_page(request: Request, token: str, db: Session = Depends(get_db)):
    """Where an account invitation lands: choose a password, and you are in."""
    from app.services import account_invites

    return templates.TemplateResponse(request, "auth/join.html", {
        "current_user": None,
        "email": account_invites.resolve(db, token),
        "token": token,
    })


@router.post("/dashboard/admin/waitlist/remove", response_class=RedirectResponse)
def admin_remove_from_waitlist(
    request: Request,
    email: str = Form(...),
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Delete one address, which is how the promise on the signup page is kept.

    POST, because a GET with side effects is reachable from a link and from
    anything that prefetches. Same reason logout is a form.
    """
    from sqlalchemy import text

    set_rls_context(db, context="job")
    db.execute(
        text("DELETE FROM waitlist WHERE email = :e"),
        {"e": email.strip().lower()},
    )
    db.commit()
    logger.info("Removed an address from the waiting list")
    return RedirectResponse(url="/dashboard/admin", status_code=303)


@router.get("/signup", response_class=HTMLResponse)
def signup_page(request: Request):
    """Render signup page with plan selection.

    When registration is closed this used to redirect to /login, which is why
    every "Get started free" button on the site appeared to do nothing: you
    clicked, the page did not change, and nothing said why. It renders a page
    that explains itself instead, and takes an address to notify.
    """
    if not settings.ENABLE_REGISTRATION:
        return templates.TemplateResponse(request, "auth/signup_closed.html", {
            "current_user": None,
        })

    return templates.TemplateResponse(request, "auth/signup.html", {
        "current_user": None
    })


@router.get("/reset", response_class=HTMLResponse)
def reset_page(request: Request, token: str):
    """Render the set-new-password page (link from the reset email). The token
    is validated when the form posts to /api/v1/auth/set-password."""
    return templates.TemplateResponse(request, "auth/reset.html", {
        "token": token,
        "current_user": None
    })


@router.get("/verify", response_class=HTMLResponse)
def verify_page(
    request: Request,
    token: Optional[str] = None,
    email: Optional[str] = None,
    db: Session = Depends(get_db)
):
    """Render email verification page.

    With ?token= (magic link): verify immediately. Without a token: render
    the 6-digit code entry form (?email= prefills the address)."""
    from app.services.auth_service import AuthService

    auth_service = AuthService(db)

    if not token:
        return templates.TemplateResponse(request, "auth/verify.html", {
            "mode": "code_entry",
            "email": email or "",
            "current_user": None
        })

    try:
        session = auth_service.verify_email(token)

        # Check for pending invite cookie — redirect to accept-invite if present
        pending_invite = request.cookies.get("pending_invite")
        if pending_invite:
            response = RedirectResponse(
                # A cookie is whatever the browser sends, so it goes into the
                # address as one encoded value and nothing else.
                url=f"/accept-invite?token={quote(pending_invite, safe='')}",
                status_code=302
            )
            response.set_cookie(
                key="session_token",
                value=session._raw_token,
                max_age=settings.SESSION_EXPIRY_DAYS * 24 * 60 * 60,
                httponly=True,
                secure=settings.is_production,
                samesite="lax"
            )
            response.delete_cookie("pending_invite")
            return response

        # Set session cookie (use raw token, not the hash stored in DB)
        response = templates.TemplateResponse(request, "auth/verify.html", {
            "success": True,
            "current_user": None
        })
        response.set_cookie(
            key="session_token",
            value=session._raw_token,
            max_age=settings.SESSION_EXPIRY_DAYS * 24 * 60 * 60,
            httponly=True,
            secure=settings.is_production,
            samesite="lax"
        )
        return response

    except ValueError as e:
        return templates.TemplateResponse(request, "auth/verify.html", {
            "success": False,
            "error_message": str(e),
            "current_user": None
        })


@router.get("/accept-invite", response_class=HTMLResponse)
def accept_invite_page(
    request: Request,
    token: str,
    db: Session = Depends(get_db)
):
    """Handle team invitation acceptance flow."""
    from app.services.team_service import TeamService

    team_service = TeamService(db)
    user = get_current_user_optional(request, db)

    # Validate the invite token
    try:
        details = team_service.get_invite_details(token)
    except ValueError as e:
        return templates.TemplateResponse(request, "auth/accept_invite.html", {
            "current_user": user,
            "error": str(e),
        })

    # The invitee's address comes from resolving the token, which works without
    # a row-level security context. Reading website_members directly here found
    # nothing as the production role: whoever opened the link was told the
    # invitation did not exist.
    invitee_email = details["invitee_email"]

    if user:
        # User is logged in
        if user.email.lower() == invitee_email.lower():
            # Email matches, so accept. Accepting reads and updates
            # website_members, whose policies match on the caller's address.
            from app.database import set_rls_context
            set_rls_context(db, context="user", user_email=user.email)
            try:
                result = team_service.accept_invitation(token, user.email)
                return templates.TemplateResponse(request, "auth/accept_invite.html", {
                    "current_user": user,
                    "accepted": True,
                    "website_name": details["website_name"],
                    "website_id": result["website_id"],
                    "role": details["role"],
                })
            except ValueError as e:
                return templates.TemplateResponse(request, "auth/accept_invite.html", {
                    "current_user": user,
                    "error": str(e),
                })
        else:
            # Wrong email
            return templates.TemplateResponse(request, "auth/accept_invite.html", {
                "current_user": user,
                "wrong_email": True,
                "invitee_email": invitee_email,
                "current_email": user.email,
                "token": token,
            })
    else:
        # Not logged in. Someone with an account signs in; someone without one
        # sets a password here and the account is created from the invitation.
        # There is no third path: on an instance with registration closed, and
        # that is the normal configuration, /signup would refuse them.
        from app.models.user import User

        has_account = (
            db.query(User).filter(User.email == invitee_email).first() is not None
        )

        # Set pending_invite cookie so /verify redirects back here
        response = templates.TemplateResponse(request, "auth/accept_invite.html", {
            "current_user": None,
            "needs_login": True,
            "has_account": has_account,
            "token": token,
            "website_name": details["website_name"],
            "website_domain": details["website_domain"],
            "role": details["role"],
            "invited_by": details["invited_by"],
            "invitee_email": invitee_email,
        })
        response.set_cookie(
            key="pending_invite",
            value=token,
            max_age=settings.SESSION_EXPIRY_DAYS * 24 * 60 * 60,
            httponly=True,
            secure=settings.is_production,
            samesite="lax"
        )
        return response


@router.get("/dashboard", response_class=HTMLResponse)
def dashboard_index(
    request: Request,
    current_user: User = Depends(get_current_user),
    website_service: WebsiteService = Depends(get_website_service),
    db: Session = Depends(get_db)
):
    """Render dashboard index page with list of websites."""
    logger.info(f"Dashboard index request from user: {mask_email(current_user.email)}")

    # Get all websites for the user
    websites = website_service.get_user_websites(current_user.email)

    # This month's usage, from the counter the limit is enforced against, so
    # the number shown here and the number that refuses an event are the same
    # number. A primary-key lookup rather than a count over pageviews.
    usage = get_usage(db, current_user.email)

    return templates.TemplateResponse(request, "dashboard/index.html", {
        "current_user": current_user,
        "websites": websites,
        "activity": recent_activity(
            db, [w.id for w in websites],
            zones={w.id: site_timezone(w) for w in websites},
        ),
        "usage": usage,
        "website_cap": settings.MAX_WEBSITES_PER_ACCOUNT,
    })


@router.get("/dashboard/cross-domain", response_class=HTMLResponse)
def cross_domain_dashboard(
    request: Request,
    current_user: User = Depends(get_current_user),
    website_service: WebsiteService = Depends(get_website_service)
):
    """Render cross-domain analytics dashboard showing aggregated stats across all websites."""
    logger.info(f"Cross-domain dashboard request from user: {mask_email(current_user.email)}")

    # Get all websites for the user
    websites = website_service.get_user_websites(current_user.email)

    # Prepare website data for frontend
    website_ids = [str(website.id) for website in websites]
    websites_dict = {
        str(website.id): {
            "name": website.name,
            "domain": website.domain
        }
        for website in websites
    }

    return templates.TemplateResponse(request, "dashboard/cross_domain.html", {
        "current_user": current_user,
        "websites": websites_dict,
        "website_ids": website_ids
    })


@router.get("/dashboard/website/{website_id}", response_class=HTMLResponse)
def website_dashboard(
    request: Request,
    website_id: int,
    range: Optional[str] = "7d",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    compare: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    analytics_service: AnalyticsService = Depends(get_analytics_service),
    website_service: WebsiteService = Depends(get_website_service)
):
    """Render website analytics dashboard."""
    logger.info(
        f"Website dashboard request: website_id={website_id}, user={mask_email(current_user.email)}, "
        f"compare={compare}, filters={FilterSet.from_query(request.query_params)}"
    )

    # Verify website ownership
    website = website_service.get_website_by_id(website_id, current_user.email)
    if not website:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Website not found or access denied"
        )

    # The range, in the website's zone, and what to compare it against
    tz = site_timezone(website)
    window = resolve_range(range, tz, start_date, end_date)
    start, end = window.start, window.end
    mode = compare_mode(compare)

    filters = FilterSet.from_query(request.query_params)

    # The website's default view (#298): opened without filters, and without
    # the view=all that "Clear all" leaves, the overview shows the filters its
    # team saved. A redirect rather than applying them quietly, so the chips,
    # the address and every number agree on what is shown.
    if website.default_view and not filters and request.query_params.get("view") != "all":
        carried = [(k, v) for k, v in request.query_params.multi_items() if k != "view"]
        query = urlencode(carried)
        return RedirectResponse(
            url=f"/dashboard/website/{website_id}?{query + '&' if query else ''}{website.default_view}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    # Get dashboard stats with filters
    try:
        stats = analytics_service.get_dashboard_stats(
            website_id=website_id,
            start_date=start,
            end_date=end,
            compare=bool(mode),
            filters=filters,
            tz=tz,
            bucket=window.bucket,
            previous=window.previous(mode) if mode else None
        )

        # Get live visitors count
        realtime_stats = analytics_service.get_realtime_stats(website_id=website_id)
        live_visitors = realtime_stats.get('current_visitors', 0)

        # Get 404 errors
        errors_404 = analytics_service.get_404_errors(
            website_id=website_id,
            start_date=start,
            end_date=end,
            limit=20,
            filters=filters
        )

        # Page speed, from sites that added the vitals script (#228). Nothing
        # about a visitor is stored with it, so the only filter it can take
        # is the device.
        from app.services import web_vitals
        vitals = web_vitals.summary(
            analytics_service.db, website_id, start, end,
            device=next((f.value for f in filters.filters
                         if f.dimension == "device" and f.operator == "is"), None),
        )

        # Get custom events summary
        custom_events = analytics_service.get_custom_events_summary(
            website_id=website_id,
            start_date=start,
            end_date=end,
            filters=filters
        )

        # Get file downloads
        file_downloads = analytics_service.get_file_downloads(
            website_id=website_id,
            start_date=start,
            end_date=end,
            filters=filters
        )

        # The team's notes on the days the graph shows, and whether this
        # person may change them: owner and admin, as for goals.
        from app.models.website_member import MemberRole
        from app.services.team_service import TeamService
        annotations = annotations_in_window(analytics_service.db, website_id, window)
        role = TeamService(analytics_service.db).check_website_access(
            current_user.email, website_id
        )
        can_annotate = role in (MemberRole.OWNER, MemberRole.ADMIN)

    except Exception as e:
        logger.error(f"Error getting dashboard stats: {e}", exc_info=True)
        # An error page, not a page of zeros: zeros read as a day without
        # traffic. 503 so that monitoring and htmx both see a failure.
        return templates.TemplateResponse(
            request,
            "dashboard/stats_error.html",
            {"current_user": current_user, "website": website},
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    # Add file_downloads to stats dictionary
    stats['file_downloads'] = file_downloads

    # A website that has never recorded a single pageview gets the first-visit
    # guide instead of a dashboard of zeros. Any pageview at all, not one in
    # the selected range: a quiet week is not a new website.
    from app.models.pageview import Pageview
    never_recorded = analytics_service.db.query(Pageview.id).filter(
        Pageview.website_id == website_id
    ).limit(1).first() is None

    # How much was left out as hosting-provider traffic, for one quiet line
    # under the graph. For the range, not for the filters: it is about what
    # the page as a whole does not count.
    hosting_kept_out = analytics_service.count_kept_out(website_id, start, end)

    return templates.TemplateResponse(request, "dashboard/website.html", {
        "current_user": current_user,
        "website": website,
        "never_recorded": never_recorded,
        "hosting_kept_out": hosting_kept_out,
        "stats": stats,
        "live_visitors": live_visitors,
        "errors_404": errors_404,
        "custom_events": custom_events,
        "vitals": vitals,
        "annotations": annotations,
        "can_annotate": can_annotate,
        "annotation_max_length": MAX_NOTE_LENGTH,
        "default_view": website.default_view,
        **_range_context(window, mode),
        **_filter_context(filters, goal_names(analytics_service.db, website_id, filters)),
    })


def default_view_of(query: str) -> Optional[str]:
    """The filters in a query string, normalised as the overview writes
    them, or None when there are none. Only filters: the range, the
    comparison and anything else in the address are not part of a view."""
    view = FilterSet.from_query(dict(parse_qsl(query or "", keep_blank_values=False))).query_string()
    return view if view and len(view) <= 2048 else None


@router.post("/dashboard/website/{website_id}/default-view", response_class=RedirectResponse)
def save_default_view(
    website_id: int,
    view: str = Form(""),
    back: str = Form(""),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Save the filters shown as the overview's default, or clear it with an
    empty view. Owner and admin, as for goals and notes: it changes what the
    whole team sees first."""
    from app.models.website import Website
    from app.models.website_member import MemberRole
    from app.services.team_service import require_website_role_or_404

    require_website_role_or_404(db, current_user.email, website_id, MemberRole.ADMIN)
    website = db.query(Website).filter(Website.id == website_id).first()
    if website is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Website not found")
    website.default_view = default_view_of(view)
    db.commit()
    logger.info(f"Default view {'saved' if website.default_view else 'cleared'}: website_id={website_id}")

    # Back to the page as it was, through the same normalisation: an address
    # put together here, never one taken from the form as it stands.
    range_items = [(k, v) for k, v in parse_qsl(back or "") if k in ("range", "start_date", "end_date", "compare")]
    shown = default_view_of(back) or ""
    query = urlencode(range_items + ([] if shown else [("view", "all")]))
    if shown:
        query = f"{query}&{shown}" if query else shown
    return RedirectResponse(url=f"/dashboard/website/{website_id}?{query}", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/dashboard/website/{website_id}/stats", response_class=HTMLResponse)
def website_stats_partial(
    request: Request,
    website_id: int,
    range: Optional[str] = "7d",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    analytics_service: AnalyticsService = Depends(get_analytics_service),
    website_service: WebsiteService = Depends(get_website_service)
):
    """Get stats cards partial for auto-refresh."""
    from datetime import timezone

    website = website_service.get_website_by_id(website_id, current_user.email)
    if not website:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Website not found or access denied"
        )

    # Parse date range
    window = resolve_range(range, site_timezone(website), start_date, end_date)
    start, end = window.start, window.end

    # Get stats
    try:
        stats = analytics_service.get_dashboard_stats(
            website_id=website_id,
            start_date=start,
            end_date=end,
            tz=site_timezone(website)
        )
        realtime_stats = analytics_service.get_realtime_stats(website_id=website_id)
    except Exception:
        return _stats_unavailable()

    return templates.TemplateResponse(request, "dashboard/_stats_cards.html", {
        "stats": stats,
        "realtime_stats": realtime_stats
    })


@router.get("/dashboard/website/{website_id}/stats-basic", response_class=HTMLResponse)
def website_stats_basic_partial(
    request: Request,
    website_id: int,
    range: Optional[str] = "7d",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    compare: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    analytics_service: AnalyticsService = Depends(get_analytics_service),
    website_service: WebsiteService = Depends(get_website_service)
):
    """The headline numbers, for the ten-second refresh."""
    from datetime import timezone

    website = website_service.get_website_by_id(website_id, current_user.email)
    if not website:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Website not found or access denied"
        )

    # The same range and comparison as the page this refreshes
    tz = site_timezone(website)
    window = resolve_range(range, tz, start_date, end_date)
    start, end = window.start, window.end
    mode = compare_mode(compare)

    filters = FilterSet.from_query(request.query_params)

    # Get stats with filters
    try:
        stats = analytics_service.get_dashboard_stats(
            website_id=website_id,
            start_date=start,
            end_date=end,
            compare=bool(mode),
            filters=filters,
            tz=tz,
            bucket=window.bucket,
            previous=window.previous(mode) if mode else None
        )
    except Exception:
        return _stats_unavailable()

    return templates.TemplateResponse(request, "dashboard/_stats_basic.html", {
        "stats": stats,
        "compare_mode": mode or "",
        # The visitors tile leaves its engaged line out when the page is
        # already filtered on it.
        "active_filters": filters.dimensions(),
        "tiles_can_filter": True,
    })


@router.get("/dashboard/website/{website_id}/live", response_class=HTMLResponse)
def website_live_partial(
    request: Request,
    website_id: int,
    current_user: User = Depends(get_current_user),
    analytics_service: AnalyticsService = Depends(get_analytics_service),
    website_service: WebsiteService = Depends(get_website_service)
):
    """Get live visitors count for auto-refresh."""
    website = website_service.get_website_by_id(website_id, current_user.email)
    if not website:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Website not found or access denied"
        )

    try:
        realtime_stats = analytics_service.get_realtime_stats(website_id=website_id)
    except Exception:
        return _stats_unavailable()
    live_visitors = realtime_stats.get('current_visitors', 0)

    return templates.TemplateResponse(request, "dashboard/_live.html", {
        "live_visitors": live_visitors
    })


@router.get("/dashboard/website/{website_id}/settings", response_class=HTMLResponse)
def website_settings(
    request: Request,
    website_id: int,
    current_user: User = Depends(get_current_user),
    website_service: WebsiteService = Depends(get_website_service),
    db: Session = Depends(get_db)
):
    """Render website settings page."""
    logger.info(f"Website settings request: website_id={website_id}, user={mask_email(current_user.email)}")

    # Verify website ownership
    website = website_service.get_website_by_id(website_id, current_user.email)
    if not website:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Website not found or access denied"
        )

    # Read-only: rendering a page should not write a row. Saving creates it if
    # it does not exist yet, which is what the traffic alerts section relies
    # on. Until that section existed nothing in the interface ever reached
    # this table, so the hourly spike check found no settings for any website
    # and could never fire.
    from app.models.alert_settings import AlertSettings

    alert_settings = db.query(AlertSettings).filter(
        AlertSettings.website_id == website_id
    ).first()

    # H16: do not expose the session token to JS. Templates authenticate API
    # calls via the httponly session_token cookie (SameSite=Lax mitigates CSRF).
    return templates.TemplateResponse(request, "dashboard/settings.html", {
        "current_user": current_user,
        "website": website,
        "alert_settings": alert_settings,
        "base_url": settings.BASE_URL,
        "user_email": current_user.email,
        "activity": recent_activity(
            db, [website.id], zones={website.id: site_timezone(website)}
        )[website.id],
        "site_timezone": site_timezone(website),
        "timezone_choices": timezone_choices(),
        # The export form's period: the last 30 days, ending today where the
        # site is.
        "export_to": local_date(datetime.now(timezone.utc), site_timezone(website)).isoformat(),
        "export_from": (local_date(datetime.now(timezone.utc), site_timezone(website))
                        - timedelta(days=29)).isoformat(),
        # Shown beside the blocking rules, so "leave my own visits out" is
        # one click and nobody has to look their address up. Sent to the
        # person it belongs to and written nowhere.
        "own_address": get_client_ip(request),
    })


@router.get("/dashboard/website/{website_id}/team", response_class=HTMLResponse)
def website_team(
    request: Request,
    website_id: int,
    current_user: User = Depends(get_current_user),
    website_service: WebsiteService = Depends(get_website_service)
):
    """Render team management page."""
    logger.info(f"Team management request: website_id={website_id}, user={mask_email(current_user.email)}")

    # Verify website access (ownership or team member)
    website = website_service.get_website_by_id(website_id, current_user.email)
    if not website:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Website not found or access denied"
        )

    # H16: do not expose the session token to JS. Templates authenticate API
    # calls via the httponly session_token cookie (SameSite=Lax mitigates CSRF).
    return templates.TemplateResponse(request, "dashboard/team.html", {
        "current_user": current_user,
        "website": website,
        "user_email": current_user.email
    })


def live_minutes(counts):
    """The live card's minute bars (#206) as SVG geometry: one bar per
    minute on a 300 by 48 canvas, scaled to the busiest minute. Attributes
    and not inline styles, which the CSP refuses. None when every minute
    was empty, so the card says so in words instead of drawing nothing."""
    total = sum(counts)
    if not total:
        return None
    top = max(counts)
    step = 300 / len(counts)
    bars = []
    for i, n in enumerate(counts):
        height = round(46 * n / top, 1) if n else 0
        bars.append({
            "x": round(i * step + 1, 1), "width": round(step - 2, 1),
            "y": round(48 - max(height, 1), 1), "height": max(height, 1),
            "empty": n == 0, "count": n, "ago": len(counts) - 1 - i,
        })
    return {"bars": bars, "total": total, "minutes": len(counts)}


@router.get("/dashboard/website/{website_id}/live-list", response_class=HTMLResponse)
def live_visitors_list(
    request: Request,
    website_id: int,
    current_user: User = Depends(get_current_user),
    analytics_service: AnalyticsService = Depends(get_analytics_service),
    website_service: WebsiteService = Depends(get_website_service)
):
    """HTMX partial: Return live visitors list HTML.

    Rendered via a Jinja2 template (autoescaping ON) so visitor-controlled
    `path` and `country` cannot inject markup (fixes stored XSS H9 / L19).
    """
    # Verify website ownership
    website = website_service.get_website_by_id(website_id, current_user.email)
    if not website:
        return HTMLResponse('<p class="text-center py-8 text-gray-500">No data</p>')

    try:
        realtime_stats = analytics_service.get_realtime_stats(website_id=website_id)
        live_visitors = realtime_stats.get('live_visitors', [])

        # Build a safe context list; the template autoescapes path/country and
        # applies the country_flag filter. Time-ago is formatted here.
        visitors = []
        for visitor in live_visitors[:10]:  # Show max 10
            visitors.append({
                "country": visitor.get('country', 'Unknown'),
                "path": visitor.get('path', '/'),
                "time_ago": _format_time_ago(visitor.get('timestamp', '')),
            })

        return templates.TemplateResponse(request, "dashboard/_live_list.html", {
            "visitors": visitors,
            "minutes": live_minutes(realtime_stats.get('per_minute') or []),
        })

    except Exception as e:
        logger.error(f"Error getting live visitors list: {e}", exc_info=True)
        return HTMLResponse('<p class="text-center py-8 text-gray-500">Error loading visitors</p>')


@router.get("/dashboard/website/{website_id}/goals", response_class=HTMLResponse)

def website_goals(
    request: Request,
    website_id: int,
    range: Optional[str] = "30d",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    analytics_service: AnalyticsService = Depends(get_analytics_service),
    website_service: WebsiteService = Depends(get_website_service)
):
    """The goals of a website, over the period and the filters in the address.

    The same two things the analytics page reads, read the same way, so a
    link from there with a campaign filter shows the campaign's conversions
    here too and not the whole site's.
    """
    filters = FilterSet.from_query(request.query_params)
    logger.info(
        f"Website goals request: website_id={website_id}, user={mask_email(current_user.email)}, "
        f"filters={filters}"
    )

    # Verify website ownership
    website = website_service.get_website_by_id(website_id, current_user.email)
    if not website:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Website not found or access denied"
        )

    # Anything not understood is the page's own thirty days, not the seven
    # resolve_range falls back to for the analytics page.
    if range not in RANGE_LABELS and range != "custom":
        range = "30d"
    window = resolve_range(range, site_timezone(website), start_date, end_date)

    # Get all goals for this website
    goals = analytics_service.get_goals_list(website_id)
    activity = goal_activity(analytics_service.db, website_id, window=window, filters=filters)
    quiet = {"conversions": 0, "rate": 0.0 if activity["visitors"] else None, "spark": None}
    # What each goal's converters went on to spend, in the currency the
    # revenue page reports in.
    from app.services.goals_service import goal_revenue
    spent = goal_revenue(analytics_service.db, website_id, window.start, window.end, filters=filters)
    nothing = {"orders": 0, "revenue": 0.0, "currency": None}

    # Convert goals to dict for JSON serialization
    goals_data = [
        {
            "id": goal.id,
            "name": goal.name,
            "event_name": goal.event_name,
            "path_pattern": goal.path_pattern,
            "event_properties": goal.event_properties,
            "value": float(goal.value) if goal.value is not None else None,
            "value_currency": goal.currency,
            "daily_target": goal.daily_target,
            "created_at": goal.created_at.isoformat() if goal.created_at else None,
            **activity["goals"].get(goal.id, quiet),
            **spent.get(goal.id, nothing),
        }
        for goal in goals
    ]

    # The currency a new value is in unless somebody types another: the one
    # the site's goals already use, else the one it sells in, else none.
    value_currency = next((g.currency for g in goals if g.currency), None)
    if value_currency is None:
        value_currency = next(
            (s["currency"] for s in spent.values() if s.get("currency")), None
        )

    # A chip per filter, each with the address that is this page without it.
    # Links and not script: a filter here only ever changes by loading again.
    from urllib.parse import quote, urlencode
    range_query = urlencode(window.params)
    items = filters.query_items()

    def without(key: str) -> str:
        rest = urlencode([item for item in items if item[0] != key], safe="/", quote_via=quote)
        return f"?{range_query}" + (f"&{rest}" if rest else "")

    # A conversion arriving now belongs on a card only when the card counts
    # everybody up to this moment. Under a filter nobody knows yet whether the
    # visitor matches, and a period that has ended does not grow.
    counts_live = not filters and window.end >= datetime.now(timezone.utc) - timedelta(minutes=1)

    # H16: do not expose the session token to JS. Templates authenticate API
    # calls via the httponly session_token cookie (SameSite=Lax mitigates CSRF).
    return templates.TemplateResponse(request, "dashboard/goals.html", {
        "current_user": current_user,
        "website": website,
        "goals": goals_data,
        "goal_visitors": activity["visitors"],
        "value_currency": value_currency or "",
        "filters": filters,
        "filter_query": filters.query_string(),
        "filter_links": {item[0]: without(item[0]) for item in items},
        "goal_names": goal_names(analytics_service.db, website_id, filters),
        "counts_live": counts_live,
        **_range_context(window),
    })


@router.get("/dashboard/website/{website_id}/campaigns", response_class=HTMLResponse)
def website_campaigns(
    request: Request,
    website_id: int,
    range: Optional[str] = "30d",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    conversions: Optional[int] = None,
    currency: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    analytics_service: AnalyticsService = Depends(get_analytics_service),
    website_service: WebsiteService = Depends(get_website_service)
):
    """What each campaign brought: visitors, conversions and revenue.

    Read over the period and the filters in the address, as the goals page
    is, so the two and the analytics page can link to each other and keep
    showing the same people.
    """
    from urllib.parse import quote, urlencode
    from app.services.campaign_report import campaign_report
    from app.services.ecommerce_service import EcommerceService

    filters = FilterSet.from_query(request.query_params)
    logger.info(
        f"Website campaigns request: website_id={website_id}, user={mask_email(current_user.email)}, "
        f"filters={filters}"
    )

    website = website_service.get_website_by_id(website_id, current_user.email)
    if not website:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Website not found or access denied"
        )

    if range not in RANGE_LABELS and range != "custom":
        range = "30d"
    window = resolve_range(range, site_timezone(website), start_date, end_date)

    db = analytics_service.db
    goals = analytics_service.get_goals_list(website_id)
    # A goal that is not this website's is no goal at all, rather than a
    # column of zeroes under somebody else's goal id.
    chosen = next((g for g in goals if g.id == conversions), None)
    resolved_currency = EcommerceService(db).resolve_currency(website_id, currency)

    report = campaign_report(
        db, website_id, window.start, window.end,
        currency=resolved_currency, filters=filters,
        goal_id=chosen.id if chosen else None,
    )

    range_query = urlencode(window.params)
    items = filters.query_items()
    filter_query = filters.query_string()

    def without(key: str) -> str:
        rest = urlencode([item for item in items if item[0] != key], safe="/", quote_via=quote)
        return f"?{range_query}" + (f"&{rest}" if rest else "")

    # Each row opens the analytics page narrowed to it. A tag the row lacks
    # cannot be asked for ("is nothing" is not a filter), so the link carries
    # the tags it has, which is the nearest thing there is.
    filtered = filters.dimensions()
    for row in report["rows"]:
        tags = [
            (key, row[key]) for key in ("utm_source", "utm_medium", "utm_campaign")
            if row[key] and key not in filtered
        ]
        row["href"] = (
            f"/dashboard/website/{website_id}?{range_query}"
            + (f"&{filter_query}" if filter_query else "")
            + (("&" + urlencode(tags, safe="/", quote_via=quote)) if tags else "")
        )

    return templates.TemplateResponse(request, "dashboard/campaigns.html", {
        "current_user": current_user,
        "website": website,
        "report": report,
        "goals": goals,
        "chosen_goal": chosen,
        "currency": resolved_currency,
        "currency_query": f"&currency={quote(currency.upper())}" if currency else "",
        "filters": filters,
        "filter_query": filter_query,
        "filter_links": {item[0]: without(item[0]) for item in items},
        "goal_names": goal_names(analytics_service.db, website_id, filters),
        **_range_context(window),
    })


@router.get("/dashboard/website/{website_id}/report/{dimension}")
def website_report(
    request: Request,
    website_id: int,
    dimension: str,
    range: Optional[str] = "30d",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    q: Optional[str] = None,
    sort: Optional[str] = "visitors",
    page: int = 1,
    format: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    analytics_service: AnalyticsService = Depends(get_analytics_service),
    website_service: WebsiteService = Depends(get_website_service)
):
    """Every row of one report: all pages, all referrers, all of a tag (#207).

    The period and the filters come from the address, as on the goals and
    campaigns pages, so "See all" from the analytics page lists the same
    visitors the short list was showing. `format=csv` answers with the rows
    as a file, the search and the sort applied.
    """
    import csv
    import io
    from urllib.parse import quote, urlencode
    from app.services.report_detail import (
        EXPORT_ROWS, REPORTS, SORTS, report_detail,
    )

    filters = FilterSet.from_query(request.query_params)
    logger.info(
        f"Website report request: website_id={website_id}, dimension={dimension}, "
        f"user={mask_email(current_user.email)}, filters={filters}"
    )

    website = website_service.get_website_by_id(website_id, current_user.email)
    report = REPORTS.get(dimension)
    if not website or report is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Website not found or access denied" if not website else "No such report"
        )

    if range not in RANGE_LABELS and range != "custom":
        range = "30d"
    window = resolve_range(range, site_timezone(website), start_date, end_date)
    if sort not in SORTS:
        sort = "visitors"
    search = (q or "").strip()[:200]
    as_file = format == "csv"

    detail = report_detail(
        analytics_service.db, website_id, report, window.start, window.end,
        filters=filters, search=search, sort=sort,
        page=1 if as_file else page,
        **({"per_page": EXPORT_ROWS} if as_file else {}),
    )

    if as_file:
        out = io.StringIO()
        sheet = csv.writer(out)
        sheet.writerow([report.label, "Visitors", "Engaged visitors", "Pageviews", "Share of pageviews (%)"])
        for row in detail["rows"]:
            # A value a spreadsheet would run as a formula is written as the
            # text it is.
            value = str(row["value"])
            if value[:1] in ("=", "+", "-", "@"):
                value = "'" + value
            sheet.writerow([value, row["visitors"], row["engaged"], row["views"], row["share"]])
        filename = f"{report.name}-{local_date(window.start, window.tz).isoformat()}.csv"
        return Response(
            content=out.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    range_query = urlencode(window.params)
    items = filters.query_items()
    filter_query = filters.query_string()
    carried = f"&{filter_query}" if filter_query else ""

    def without(key: str) -> str:
        rest = urlencode([item for item in items if item[0] != key], safe="/", quote_via=quote)
        return f"?{range_query}" + (f"&{rest}" if rest else "")

    def here(**changes) -> str:
        """This report again, with something about the listing changed."""
        listing = {"q": search, "sort": sort, "page": detail["page"], **changes}
        if listing["sort"] == "visitors":
            listing.pop("sort")
        if not listing["q"]:
            listing.pop("q")
        if listing.get("page", 1) <= 1:
            listing.pop("page", None)
        extra = urlencode(listing, quote_via=quote)
        return f"?{range_query}{carried}" + (f"&{extra}" if extra else "")

    # A row opens the analytics page narrowed to it, unless that dimension is
    # already what the page is filtered on: then the filter is the row.
    already = report.name in filters.dimensions()
    for row in detail["rows"]:
        row["href"] = None if already else (
            f"/dashboard/website/{website_id}?{range_query}{carried}&"
            + urlencode([(report.name, row["value"])], safe="/", quote_via=quote)
        )

    return templates.TemplateResponse(request, "dashboard/report.html", {
        "current_user": current_user,
        "website": website,
        "report": report,
        "reports": list(REPORTS.values()),
        "detail": detail,
        "search": search,
        "sort": sort,
        "filters": filters,
        "filter_query": filter_query,
        "filter_links": {item[0]: without(item[0]) for item in items},
        "goal_names": goal_names(analytics_service.db, website_id, filters),
        "sort_links": {name: here(sort=name, page=1) for name in SORTS},
        "prev_link": here(page=detail["page"] - 1) if detail["page"] > 1 else None,
        "next_link": here(page=detail["page"] + 1) if detail["page"] < detail["pages"] else None,
        "first_link": here(page=1),
        "clear_link": here(q="", page=1),
        "csv_link": here(page=1) + "&format=csv",
        "top_views": max((row["views"] for row in detail["rows"]), default=0),
        "top_visitors": max((row["visitors"] for row in detail["rows"]), default=0),
        **_range_context(window),
    })


@router.get("/dashboard/website/{website_id}/funnels", response_class=HTMLResponse)
def website_funnels(
    request: Request,
    website_id: int,
    current_user: User = Depends(get_current_user),
    website_service: WebsiteService = Depends(get_website_service),
    db: Session = Depends(get_db)
):
    """Render website funnels management page."""
    logger.info(f"Website funnels request: website_id={website_id}, user={mask_email(current_user.email)}")

    # Verify website ownership
    website = website_service.get_website_by_id(website_id, current_user.email)
    if not website:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Website not found or access denied"
        )

    # Get all funnels for this website
    funnels = website_service.get_funnels(website_id)

    # Convert funnels to dict for JSON serialization
    funnels_data = [
        {
            "id": funnel.id,
            "name": funnel.name,
            "steps": funnel.steps,
            "ordered": bool(funnel.ordered),
            "created_at": funnel.created_at.isoformat() if funnel.created_at else None
        }
        for funnel in funnels
    ]

    # H16: do not expose the session token to JS. Templates authenticate API
    # calls via the httponly session_token cookie (SameSite=Lax mitigates CSRF).
    return templates.TemplateResponse(request, "dashboard/funnels.html", {
        "current_user": current_user,
        "website": website,
        "funnels": funnels_data
    })


@router.get("/dashboard/website/{website_id}/events/{event_name}", response_class=HTMLResponse)
def website_event_details(
    request: Request,
    website_id: int,
    event_name: str,
    range: Optional[str] = "7d",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    analytics_service: AnalyticsService = Depends(get_analytics_service),
    website_service: WebsiteService = Depends(get_website_service)
):
    """Render custom event details page."""
    logger.info(f"Event details request: website_id={website_id}, event={event_name}, user={mask_email(current_user.email)}")

    # Verify website ownership
    website = website_service.get_website_by_id(website_id, current_user.email)
    if not website:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Website not found or access denied"
        )

    # Parse date range
    window = resolve_range(range, site_timezone(website), start_date, end_date)
    start, end = window.start, window.end

    # Get event details
    event_details = analytics_service.get_event_details(
        website_id=website_id,
        event_name=event_name,
        start_date=start,
        end_date=end
    )

    return templates.TemplateResponse(request, "dashboard/events.html", {
        "current_user": current_user,
        "website": website,
        "event_details": event_details,
        "selected_range": window.key,
        "range_label": window.label,
    })


@router.get("/dashboard/website/{website_id}/debug", response_class=HTMLResponse)
def website_debug_console(
    request: Request,
    website_id: int,
    current_user: User = Depends(get_current_user),
    website_service: WebsiteService = Depends(get_website_service)
):
    """Render live debug mode console."""
    logger.info(f"Debug console request: website_id={website_id}, user={mask_email(current_user.email)}")

    # Verify website ownership
    website = website_service.get_website_by_id(website_id, current_user.email)
    if not website:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Website not found or access denied"
        )

    return templates.TemplateResponse(request, "debug/console.html", {
        "current_user": current_user,
        "website": website
    })


@router.get("/public/{share_token}", response_class=HTMLResponse)
def public_dashboard(
    request: Request,
    share_token: str,
    range: Optional[str] = "7d",
    analytics_service: AnalyticsService = Depends(get_analytics_service),
    website_service: WebsiteService = Depends(get_website_service),
    db: Session = Depends(get_db)
):
    """
    Render public dashboard (no authentication required).

    Anyone with the share_token can view the analytics dashboard.
    No login or authentication is needed for this endpoint.
    """
    logger.info(f"Public dashboard request for token: {share_token[:8]}...")

    try:
        # Look up website by public_share_token
        website_service = WebsiteService(db)
        website = website_service.get_public_website(share_token)

        if website:
            # Anonymous viewer, but only for this one website. Policies scope
            # every following query to it rather than trusting each of them to
            # filter correctly.
            set_rls_context(db, context="public", website_id=website.id)

        if not website:
            logger.warning(f"Public dashboard not found or disabled for token: {share_token[:8]}...")
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Public dashboard not found or has been disabled"
            )

        # H8: enforce public dashboard password. If the owner enabled password
        # protection, require a valid signed access cookie (issued only after a
        # correct password POST) before returning any analytics data.
        if website.public_password_enabled and website.public_password_hash:
            if not _has_valid_public_cookie(request, website, share_token):
                logger.info(f"Public dashboard {website.id} requires password; prompting")
                return templates.TemplateResponse(
                    request, "dashboard/_public_password.html",
                    {
                        "share_token": share_token,
                        "website_name": website.name,
                        "selected_range": range,
                    },
                    status_code=status.HTTP_401_UNAUTHORIZED,
                )

        logger.info(f"Public dashboard accessed: {website.name} ({website.domain})")

        # The presets only: a shared link has no date fields
        tz = _public_timezone(db, website.id)
        window = resolve_range(range, tz)
        start, end = window.start, window.end

        # Get dashboard stats (no filters for public view)
        stats = analytics_service.get_dashboard_stats(
            website_id=website.id,
            start_date=start,
            end_date=end,
            compare=True,
            tz=tz,
            bucket=window.bucket,
            previous=window.previous()
        )

        # Get live visitors count
        realtime_stats = analytics_service.get_realtime_stats(website_id=website.id)
        live_visitors = realtime_stats.get('current_visitors', 0)

        # Get 404 errors
        errors_404 = analytics_service.get_404_errors(
            website_id=website.id,
            start_date=start,
            end_date=end,
            limit=20
        )

        # Get custom events summary
        custom_events = analytics_service.get_custom_events_summary(
            website_id=website.id,
            start_date=start,
            end_date=end
        )

        return templates.TemplateResponse(request, "dashboard/public.html", {
            "website": website,
            "stats": stats,
            "live_visitors": live_visitors,
            "errors_404": errors_404,
            "custom_events": custom_events,
            "selected_range": window.key,
            "range_label": window.label,
            "is_public_view": True
        })

    except HTTPException:
        raise

    except Exception as e:
        logger.error(f"Error rendering public dashboard: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An error occurred while loading the dashboard"
        )


@router.get("/public/{share_token}/pulse.json")
def public_pulse(
    request: Request,
    share_token: str,
    analytics_service: AnalyticsService = Depends(get_analytics_service),
    db: Session = Depends(get_db)
):
    """A few numbers from a public dashboard, as JSON.

    For a page that wants to show its own traffic, as the marketing site's
    home page does. It answers with nothing the public dashboard at the same
    token does not already print: thirty days by day, today by hour, the
    people online and the five most read pages. A dashboard behind a password
    answers 401 here, the same as the page would.
    """
    from fastapi.responses import JSONResponse

    website = WebsiteService(db).get_public_website(share_token)
    if not website:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    set_rls_context(db, context="public", website_id=website.id)
    if website.public_password_enabled and website.public_password_hash:
        if not _has_valid_public_cookie(request, website, share_token):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Password required")

    tz = _public_timezone(db, website.id)
    month = resolve_range("30d", tz)
    today = resolve_range("today", tz)
    try:
        by_day = analytics_service.get_dashboard_stats(
            website_id=website.id, start_date=month.start, end_date=month.end,
            tz=tz, bucket=month.bucket)
        by_hour = analytics_service.get_dashboard_stats(
            website_id=website.id, start_date=today.start, end_date=today.end,
            tz=tz, bucket=today.bucket)
        online = analytics_service.get_realtime_stats(website_id=website.id).get('current_visitors', 0)
    except Exception as e:
        logger.error(f"Error building public pulse: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Unavailable")

    def series(stats):
        return [
            {"at": point["date"], "visitors": point.get("visitors", 0), "views": point.get("views", 0)}
            for point in stats.get("timeseries", [])
        ]

    body = {
        "name": website.name,
        "timezone": tz,
        "online": online,
        "month": {
            "visitors": by_day.get("unique_visitors", 0),
            "pageviews": by_day.get("total_pageviews", 0),
            "days": series(by_day),
        },
        "today": {
            "visitors": by_hour.get("unique_visitors", 0),
            "pageviews": by_hour.get("total_pageviews", 0),
            "hours": series(by_hour),
        },
        "top_pages": [
            {"path": page["path"], "views": page["views"]}
            for page in by_day.get("top_pages", [])[:5]
        ],
    }
    # Short and public: the numbers move slowly and a page full of readers
    # should not become a query per reader.
    return JSONResponse(body, headers={"Cache-Control": "public, max-age=60"})


@router.post("/public/{share_token}", response_class=HTMLResponse)
def public_dashboard_verify(
    request: Request,
    share_token: str,
    password: str = Form(...),
    range: Optional[str] = "7d",
    db: Session = Depends(get_db)
):
    """
    H8: verify a public dashboard password and, on success, issue a signed
    (HMAC) access cookie, then redirect to the dashboard. Mirrors the check in
    dashboard_password.verify_dashboard_password (PasswordService.verify_password).
    """
    from app.services.password_service import PasswordService
    from app.middleware.rate_limit import rate_limiter
    from app.utils.network import get_client_ip

    # Brute-force gate: this endpoint mints the access cookie, so it needs the
    # same throttle as the API verify route (5 attempts / 15 min per IP+token).
    ip = get_client_ip(request)
    if rate_limiter.is_rate_limited(f"pubpwd:{ip}:{share_token}", limit=5, window_seconds=900):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many attempts. Please try again later."
        )

    website_service = WebsiteService(db)
    website = website_service.get_public_website(share_token)
    if not website:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Public dashboard not found or has been disabled"
        )

    # share_token was just looked up, so it is one that exists. range is
    # whatever the form sent, and goes in as one encoded value.
    redirect_url = f"/public/{quote(share_token, safe='')}"
    if range:
        redirect_url += f"?range={quote(range, safe='')}"

    # No password configured -> nothing to verify, just go to the dashboard.
    if not website.public_password_enabled or not website.public_password_hash:
        return RedirectResponse(url=redirect_url, status_code=303)

    # Verify the submitted password against the stored hash.
    is_valid = PasswordService.verify_password(password, website.public_password_hash)
    if not is_valid:
        logger.info(f"Incorrect public dashboard password for website {website.id}")
        return templates.TemplateResponse(
            request, "dashboard/_public_password.html",
            {
                "share_token": share_token,
                "website_name": website.name,
                "selected_range": range,
                "error": "Incorrect password. Please try again.",
            },
            status_code=status.HTTP_401_UNAUTHORIZED,
        )

    # Correct password -> issue signed access cookie and redirect (303 so the
    # browser re-requests with GET and sends the new cookie). The password
    # state is baked in: changing/removing the password kills old unlocks.
    signed = _public_dashboard_serializer().dumps(
        {"t": share_token, "p": _public_pw_state(website)}
    )
    response = RedirectResponse(url=redirect_url, status_code=303)
    response.set_cookie(
        key=_public_cookie_name(share_token),
        value=signed,
        max_age=PUBLIC_DASHBOARD_COOKIE_MAX_AGE,
        httponly=True,
        secure=settings.is_production,
        samesite="lax",
    )
    return response


@router.get("/dashboard/website/{website_id}/revenue", response_class=HTMLResponse)
def website_revenue_dashboard(
    request: Request,
    website_id: int,
    range: Optional[str] = "30d",
    currency: Optional[str] = None,  # None = the site's most-used currency
    current_user: User = Depends(get_current_user),
    website_service: WebsiteService = Depends(get_website_service),
    db: Session = Depends(get_db)
):
    """Render revenue analytics dashboard."""
    logger.info(f"Revenue dashboard request: website_id={website_id}, user={mask_email(current_user.email)}")

    # Verify website ownership
    website = website_service.get_website_by_id(website_id, current_user.email)
    if not website:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Website not found or access denied"
        )

    # Parse date range
    start, end = parse_date_range(range)

    # Get revenue data
    try:
        from app.services.ecommerce_service import EcommerceService
        ecommerce_service = EcommerceService(db)

        # Get revenue stats
        revenue_stats = ecommerce_service.get_revenue_stats(
            website_id=website_id,
            start_date=start,
            end_date=end,
            currency=currency
        )

        # Get conversion funnel for conversion rate
        funnel = ecommerce_service.get_conversion_funnel(
            website_id=website_id,
            start_date=start,
            end_date=end
        )
        revenue_stats['conversion_rate'] = funnel.get('overall_conversion', 0)

        # Get top products
        top_products = ecommerce_service.get_top_products(
            website_id=website_id,
            start_date=start,
            end_date=end,
            limit=10,
            currency=currency
        )

        # Get revenue timeseries for chart
        revenue_chart = ecommerce_service.get_revenue_timeseries(
            website_id=website_id,
            start_date=start,
            end_date=end,
            currency=currency,
            tz=site_timezone(website)
        )

    except Exception as e:
        logger.error(f"Error getting revenue data: {e}", exc_info=True)
        # Return empty data on error
        revenue_stats = {
            'total_revenue': 0,
            'total_transactions': 0,
            'average_order_value': 0,
            'total_tax': 0,
            'total_shipping': 0,
            'unique_customers': 0,
            'currency': currency,
            'conversion_rate': 0
        }
        top_products = {'products': [], 'total_products': 0}
        revenue_chart = {'data': [], 'total_revenue': 0, 'total_transactions': 0}

    return templates.TemplateResponse(request, "dashboard/revenue.html", {
        "current_user": current_user,
        "website": website,
        "revenue_stats": revenue_stats,
        "top_products": top_products,
        "revenue_chart": revenue_chart,
        "selected_range": range,
        # The resolved currency (revenue_stats.currency), not the raw query
        # param: with no ?currency= the param is None, and Jinja renders a
        # None straight into the Alpine x-data string as the literal text
        # "None" — the currency dropdown showed "None" instead of the site's
        # actual auto-detected currency.
        "selected_currency": revenue_stats.get("currency", "USD")
    })


@router.get("/dashboard/website/{website_id}/export-csv")
def export_csv(
    request: Request,
    website_id: int,
    range: str = "7d",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Export analytics data as CSV file.
    
    User flow:
    1. User clicks "Export CSV" button on dashboard
    2. CSV file downloads with format: argusmetrics-{website_name}-{date}.csv
    3. Contains: Date, Pageviews, Visitors, Bounce Rate, Top Pages, etc.
    """
    from fastapi.responses import StreamingResponse
    from io import StringIO
    from app.utils.csv_safe import SafeWriter
    from datetime import datetime, timedelta, timezone
    
    # Get website
    website_service = WebsiteService(db)
    website = website_service.get_website_by_id(website_id, current_user.email)
    if not website:
        raise HTTPException(status_code=404, detail="Website not found")
    
    # Calculate date range
    tz = site_timezone(website)
    window = resolve_range(range, tz, start_date, end_date)
    start, end = window.start, window.end

    # The filters of the page the button was on. A file of unfiltered numbers
    # from a filtered page would be a different report from the one on screen.
    filters = FilterSet.from_query(request.query_params)

    # Get analytics data
    analytics_service = AnalyticsService(db)
    stats = analytics_service.get_dashboard_stats(
        website_id=website.id,
        start_date=start,
        end_date=end,
        compare=False,
        filters=filters,
        tz=tz,
        bucket=window.bucket
    )
    
    # Create CSV in memory
    output = StringIO()
    writer = SafeWriter(output)
    
    # Write header
    writer.writerow(['Argusmetrics - Analytics Export'])
    writer.writerow(['Website:', website.name])
    writer.writerow(['Domain:', website.domain])
    # The dates of the first and last row below, which are days in the
    # website's zone.
    writer.writerow(['Date Range:', f"{local_date(start, tz).isoformat()} to {local_date(end, tz).isoformat()}"])
    writer.writerow(['Exported:', datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')])
    # Only when there are any, and one per row, so the file says what it was
    # narrowed to and an unfiltered export is the file it always was.
    for item in filters.filters:
        writer.writerow(['Filter:', f"{item.label} {item.operator_label}", item.value])
    for key, value in filters.properties.items():
        writer.writerow(['Filter:', f"Property {key} is", value])
    writer.writerow([])
    
    # Summary stats
    writer.writerow(['SUMMARY'])
    writer.writerow(['Total Pageviews', stats.get('total_pageviews', 0)])
    writer.writerow(['Unique Visitors', stats.get('unique_visitors', 0)])
    writer.writerow(['Bounce Rate', f"{stats.get('bounce_rate', 0):.1f}%"])
    writer.writerow(['Avg. Visit Duration', f"{stats.get('avg_visit_seconds', 0):.0f}s"])
    writer.writerow([])
    
    # Pageviews over time
    writer.writerow(['PAGEVIEWS OVER TIME'])
    writer.writerow(['Date', 'Pageviews'])
    for item in stats.get('timeseries', []):
        writer.writerow([item['date'], item['views']])
    writer.writerow([])

    # The team's notes on those days, so the file explains its own numbers.
    # Only when there are any: most exports have none, and a script reading
    # the sections in order should not meet an empty one.
    notes = annotations_in_window(db, website.id, window)
    if notes:
        writer.writerow(['NOTES'])
        writer.writerow(['Date', 'Note'])
        for item in notes:
            writer.writerow([item['day'], item['note']])
        writer.writerow([])

    # Top pages
    writer.writerow(['TOP PAGES'])
    writer.writerow(['Page', 'Views', 'Percentage'])
    for page in stats.get('top_pages', [])[:20]:
        pct = (page['views'] / stats.get('total_pageviews', 1)) * 100 if stats.get('total_pageviews', 0) > 0 else 0
        writer.writerow([page['path'], page['views'], f"{pct:.1f}%"])
    writer.writerow([])
    
    # Referrers
    writer.writerow(['TOP REFERRERS'])
    writer.writerow(['Referrer', 'Views', 'Percentage'])
    for ref in stats.get('top_referrers', [])[:20]:
        pct = (ref['views'] / stats.get('total_pageviews', 1)) * 100 if stats.get('total_pageviews', 0) > 0 else 0
        writer.writerow([ref['referrer'] or 'Direct', ref['views'], f"{pct:.1f}%"])
    writer.writerow([])
    
    # Countries
    writer.writerow(['TOP COUNTRIES'])
    writer.writerow(['Country', 'Views', 'Percentage'])
    for country in stats.get('top_countries', [])[:20]:
        pct = (country['views'] / stats.get('total_pageviews', 1)) * 100 if stats.get('total_pageviews', 0) > 0 else 0
        writer.writerow([country['country'], country['views'], f"{pct:.1f}%"])
    writer.writerow([])
    
    # Devices
    writer.writerow(['DEVICES'])
    writer.writerow(['Device', 'Count'])
    for device, count in stats.get('devices', {}).items():
        writer.writerow([device.capitalize(), count])
    writer.writerow([])
    
    # Browsers
    writer.writerow(['TOP BROWSERS'])
    writer.writerow(['Browser', 'Views'])
    for browser in stats.get('top_browsers', [])[:20]:
        writer.writerow([browser['browser'], browser['views']])

    # Operating systems, versions, languages, hostnames, screen sizes
    for name, title in visitor_dimensions.DIMENSIONS:
        writer.writerow([])
        writer.writerow([title.upper()])
        writer.writerow([title, 'Views'])
        for item in stats.get('dimensions', {}).get(name, []):
            writer.writerow([item['label'], item['views']])
    
    # Prepare response
    output.seek(0)
    filename = f"argusmetrics-{website.domain.replace('.', '-')}-{datetime.now().strftime('%Y%m%d')}.csv"
    
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={
            "Content-Disposition": f"attachment; filename={filename}"
        }
    )
