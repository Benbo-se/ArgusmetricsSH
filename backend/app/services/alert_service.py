"""
Alert service for detecting and sending traffic spike alerts.

Monitors traffic patterns and sends alerts when unusual activity is detected.
"""
import logging
from html import escape
from typing import Optional
from datetime import datetime, timedelta, timezone
from sqlalchemy.orm import Session
from sqlalchemy import and_, func, or_

from app.models.pageview import Pageview
from app.services.filters import counted
from app.models.website import Website
from app.models.alert_settings import AlertSettings
from app.services.email_service import email_service
from app.services import email_layout, webhook_service
from app.config import settings

from app.utils.security import mask_email  # addresses never go to the log in full (#144)

logger = logging.getLogger(__name__)

ALERT_COOLDOWN = timedelta(hours=6)
BASELINE_DAYS = 7

#: A silent hour is reported once a day. If the tracker really is gone the
#: second mail says nothing the first did not, and after a week of silence
#: there is no usual traffic left to compare with, so the alert stops.
DROP_COOLDOWN = timedelta(hours=24)
#: What "there is always traffic at this hour" means: pageviews in this hour
#: on every one of the previous seven days, and at least this many on
#: average. A site that is sometimes empty at four in the morning must not
#: hear about it.
DROP_MIN_TYPICAL = 5


class AlertService:
    """
    Service for traffic spike detection and alerting.

    Monitors:
    - Traffic spikes (current vs typical)
    - Sends email alerts when thresholds exceeded
    """

    def __init__(self, db: Session):
        """
        Initialize alert service with database session.

        Args:
            db: SQLAlchemy database session
        """
        self.db = db
        logger.debug("AlertService initialized")

    def check_traffic_spike(self, website_id: int) -> Optional[dict]:
        """
        Check for traffic spikes on a website.

        Compares the last hour with the same hour on the previous seven days.

        Args:
            website_id: Website ID

        Returns:
            Dict with spike info if detected, None otherwise
        """
        logger.info(f"Checking traffic spike: website_id={website_id}")

        try:
            # Get alert settings
            settings = self.db.query(AlertSettings).filter(
                AlertSettings.website_id == website_id
            ).first()

            if not settings or not settings.email_enabled:
                logger.debug("Alert settings not found or disabled")
                return None

            now = datetime.now(timezone.utc)

            # Quiet after an alert. The job runs hourly and a busy spell lasts
            # longer than an hour, so without this the same spell mailed
            # someone every hour it lasted.
            if settings.last_alerted_at and settings.last_alerted_at > now - ALERT_COOLDOWN:
                logger.debug(f"Spike check skipped: alerted at {settings.last_alerted_at}")
                return None

            one_hour_ago = now - timedelta(hours=1)

            # Get pageviews in last hour
            current_hour_views = self.db.query(
                func.count(Pageview.id)
            ).filter(
                Pageview.website_id == website_id,
                counted(website_id),
                Pageview.timestamp >= one_hour_ago
            ).scalar() or 0

            # The baseline is the same clock hour on each of the previous seven
            # days, not the mean of every hour of the week. A site with
            # office-hours traffic is busy at 10:00 every day, and against a
            # mean that includes the night that read as a spike daily.
            same_hour_before = or_(*[
                and_(
                    Pageview.timestamp >= one_hour_ago - timedelta(days=d),
                    Pageview.timestamp < now - timedelta(days=d),
                )
                for d in range(1, BASELINE_DAYS + 1)
            ])
            baseline_views = self.db.query(
                func.count(Pageview.id)
            ).filter(
                Pageview.website_id == website_id,
                counted(website_id),
                same_hour_before,
            ).scalar() or 0

            # Require real history, otherwise a new site's first traffic reads
            # as a huge multiple of its own tiny average.
            typical_hourly = baseline_views / BASELINE_DAYS
            if baseline_views < BASELINE_DAYS:
                logger.debug(f"Spike check skipped: insufficient history ({baseline_views} views in the same hour over {BASELINE_DAYS} days)")
                return None

            # Check if spike detected
            threshold = settings.spike_threshold
            if typical_hourly > 0 and current_hour_views >= (typical_hourly * threshold):
                spike_data = {
                    'website_id': website_id,
                    'current_hour_views': current_hour_views,
                    'typical_hourly': round(typical_hourly, 2),
                    'threshold': threshold,
                    'spike_percentage': round((current_hour_views / typical_hourly) * 100, 2)
                }
                logger.warning(f"Traffic spike detected: {spike_data}")
                return spike_data

            logger.debug(f"No spike detected: current={current_hour_views}, typical={typical_hourly:.2f}")
            return None

        except Exception as e:
            logger.error(f"Error checking traffic spike: {e}", exc_info=True)
            return None

    def check_traffic_drop(self, website_id: int) -> Optional[dict]:
        """An hour with no pageviews where there are always some (#217).

        The usual way to learn that the tracker fell off a site, after a
        redesign or a consent tool that was set up wrongly, is to open the
        dashboard a week later. This is the hour it happened.

        Deliberately narrow: the last hour has none at all, and the same hour
        on each of the previous seven days had some, DROP_MIN_TYPICAL or more
        on average. A quiet site, or a quiet hour, never qualifies.
        """
        try:
            settings = self.db.query(AlertSettings).filter(
                AlertSettings.website_id == website_id
            ).first()
            if not settings or not settings.email_enabled or not settings.drop_enabled:
                return None

            now = datetime.now(timezone.utc)
            if settings.last_drop_alerted_at and settings.last_drop_alerted_at > now - DROP_COOLDOWN:
                return None

            one_hour_ago = now - timedelta(hours=1)
            in_hour = [
                and_(
                    Pageview.timestamp >= one_hour_ago - timedelta(days=d),
                    Pageview.timestamp < now - timedelta(days=d),
                )
                for d in range(0, BASELINE_DAYS + 1)
            ]
            counts = self.db.query(
                *[func.count(Pageview.id).filter(hour) for hour in in_hour]
            ).filter(
                Pageview.website_id == website_id,
                counted(website_id),
                Pageview.timestamp >= one_hour_ago - timedelta(days=BASELINE_DAYS),
            ).one()

            current, before = counts[0], list(counts[1:])
            if current > 0 or min(before) == 0:
                return None
            typical = sum(before) / BASELINE_DAYS
            if typical < DROP_MIN_TYPICAL:
                return None

            drop = {
                'website_id': website_id,
                'current_hour_views': 0,
                'typical_hourly': round(typical, 2),
            }
            logger.warning(f"Traffic drop detected: {drop}")
            return drop

        except Exception as e:
            logger.error(f"Error checking traffic drop: {e}", exc_info=True)
            return None

    def _deliver(
        self,
        website_id: int,
        user_email: str,
        subject: str,
        text_body: str,
        html_body: str,
        payload: dict,
    ) -> bool:
        """Send one alert on every channel the website has. True when at
        least one of them took it, which is what starts a cooldown.

        The mail goes when a mail backend is configured: without one
        send_email reports success for a mail that went nowhere. The webhook
        goes when the owner gave an address.
        """
        delivered = False

        if email_service.configured:
            if email_service.send_email(
                to=user_email, subject=subject,
                html_content=html_body, text_content=text_body,
            ):
                delivered = True
                logger.info(f"Alert mailed to {mask_email(user_email)} for website {website_id}")
            else:
                logger.error(f"Failed to mail an alert to {mask_email(user_email)} for website {website_id}")
        else:
            logger.warning(
                f"Email backend not configured - alert for website {website_id} not mailed"
            )

        webhook_url = self.db.query(AlertSettings.webhook_url).filter(
            AlertSettings.website_id == website_id
        ).scalar()
        if webhook_url:
            ok, detail = webhook_service.post_json(webhook_url, payload)
            if ok:
                delivered = True
                logger.info(f"Alert posted to the webhook of website {website_id}")
            else:
                logger.warning(f"Webhook of website {website_id} did not take the alert: {detail}")

        return delivered

    def webhook_payload(
        self, event: str, website_id: int, website_name: str, text: str, **figures
    ) -> dict:
        """The document a webhook receives. `text` is the alert as a sentence,
        which is the field a chat channel's incoming webhook prints; the rest
        is the same alert for a program."""
        return {
            "text": text,
            "event": event,
            "website": {"id": website_id, "name": website_name},
            "url": f"{settings.BASE_URL}/dashboard/website/{website_id}",
            "sent_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            **figures,
        }

    def send_drop_alert(
        self, website_id: int, drop_data: dict, user_email: str, website_name: str
    ) -> bool:
        """Tell the owner that the last hour had no pageviews at all."""
        try:
            typical = round(drop_data['typical_hourly'])
            subject = f"No traffic in the last hour - {website_name}"
            sentence = (
                f"{website_name} recorded no pageviews in the last hour. "
                f"This hour usually has about {typical}."
            )
            text_body = f"""
{sentence}

The usual hour is the same hour of the day over the previous seven days, and
every one of them had traffic. The most common cause is that the tracking
script is no longer on the site: a redesign, a new template or a consent tool.

Check that the script is still in the page, and the installation status under
the website's settings.

Argusmetrics
            """
            safe_name = escape(str(website_name))
            settings_url = f"{settings.BASE_URL}/dashboard/website/{website_id}/settings#installation"
            html_body = email_layout.render(
                eyebrow="Traffic alert",
                heading_html=f"{safe_name} recorded {email_layout.aside('no pageviews')} in the last hour.",
                preheader=f"This hour usually has about {typical}.",
                body=[
                    email_layout.comparison([
                        ("A usual hour", typical, False),
                        ("This hour", 0, True),
                    ]),
                    email_layout.text(
                        "The usual hour is the same hour of the day over the previous seven days, "
                        "and every one of them had traffic. The most common cause is that the "
                        "tracking script is no longer on the site: a redesign, a new template or "
                        "a consent tool."),
                    email_layout.button("Check the installation", settings_url),
                ],
                reason="You are getting this because traffic alerts are switched on for this website.",
            )
            delivered = self._deliver(
                website_id, user_email, subject, text_body, html_body,
                self.webhook_payload(
                    "traffic_drop", website_id, website_name, sentence,
                    current_hour_views=0, typical_hourly=drop_data['typical_hourly'],
                ),
            )
            if delivered:
                self._remember_alert(website_id, "last_drop_alerted_at")
            return delivered
        except Exception as e:
            logger.error(f"Error sending drop alert: {e}", exc_info=True)
            return False

    def send_test_webhook(self, website_id: int, website_name: str, url: str) -> tuple:
        """Post a test document to an address. (delivered, what happened)."""
        return webhook_service.post_json(url, self.webhook_payload(
            "test", website_id, website_name,
            f"This is a test from Argusmetrics for {website_name}. Alerts will arrive here.",
        ))

    def send_spike_alert(
        self,
        website_id: int,
        spike_data: dict,
        user_email: str,
        website_name: str
    ) -> bool:
        """
        Send traffic spike alert email.

        Args:
            website_id: Website ID
            spike_data: Spike information dict
            user_email: User's email address
            website_name: Website name

        Returns:
            True if alert sent successfully
        """
        logger.info(f"Sending spike alert: website_id={website_id}, to={mask_email(user_email)}")

        try:
            # Format alert email
            subject = f"Traffic Spike Alert - {website_name}"

            text_body = f"""
Traffic Spike Detected on {website_name}

Current Hour: {spike_data['current_hour_views']} pageviews
Typical Hour: {spike_data['typical_hourly']} pageviews (same hour, previous 7 days)
Spike: {spike_data['spike_percentage']}% of typical traffic

This is {spike_data['spike_percentage'] / 100:.1f}x your normal traffic level.

View your dashboard for more details.

Argusmetrics
            """

            safe_website_name = escape(str(website_name))
            times = email_layout.aside(f"{spike_data['spike_percentage'] / 100:.1f} times")
            dashboard_url = f"{settings.BASE_URL}/dashboard/website/{website_id}"
            html_body = email_layout.render(
                eyebrow="Traffic alert",
                heading_html=f"{safe_website_name} is at {times} its usual traffic.",
                preheader=f"{spike_data['current_hour_views']} pageviews this hour against a usual "
                          f"{spike_data['typical_hourly']}.",
                body=[
                    email_layout.comparison([
                        ("A usual hour", round(spike_data['typical_hourly']), False),
                        ("This hour", int(spike_data['current_hour_views']), True),
                    ]),
                    email_layout.text("The usual hour is the same hour of the day over the previous seven days. "
                                      "The dashboard shows which pages and which sources the visits are on."),
                    email_layout.button("See what is happening", dashboard_url),
                ],
                reason="You are getting this because traffic alerts are switched on for this website.",
            )

            times_number = spike_data['spike_percentage'] / 100
            success = self._deliver(
                website_id, user_email, subject, text_body, html_body,
                self.webhook_payload(
                    "traffic_spike", website_id, website_name,
                    f"{website_name} is at {times_number:.1f} times its usual traffic: "
                    f"{spike_data['current_hour_views']} pageviews this hour against a usual "
                    f"{round(spike_data['typical_hourly'])}.",
                    current_hour_views=spike_data['current_hour_views'],
                    typical_hourly=spike_data['typical_hourly'],
                    threshold=spike_data['threshold'],
                ),
            )

            if success:
                self._remember_alert(website_id)

            return success

        except Exception as e:
            # Do NOT report success on failure
            logger.error(f"Error sending spike alert: {e}", exc_info=True)
            return False

    def _remember_alert(self, website_id: int, column: str = "last_alerted_at") -> None:
        """Start the cooldown. A failure here must not turn a sent mail into a
        reported failure, so it is logged and swallowed."""
        try:
            settings = self.db.query(AlertSettings).filter(
                AlertSettings.website_id == website_id
            ).first()
            if settings:
                setattr(settings, column, datetime.now(timezone.utc))
                self.db.commit()
        except Exception as e:
            self.db.rollback()
            logger.error(f"Could not record the alert for website {website_id}: {e}")

    def _create_default_settings(self, website_id: int) -> Optional[AlertSettings]:
        """Default alert settings for a website, addressed to its owner.

        The owner rather than whoever is saving, because an admin configuring
        alerts for someone else's site should not redirect them to themselves.
        """
        from app.models.website import Website

        owner_email = self.db.query(Website.user_email).filter(
            Website.id == website_id
        ).scalar()

        if not owner_email:
            logger.warning(f"No website {website_id}; cannot create alert settings")
            return None

        settings = AlertSettings(
            website_id=website_id,
            spike_threshold=2.0,
            email_enabled=True,
            alert_email=owner_email,
        )
        self.db.add(settings)
        self.db.flush()
        logger.info(f"Created alert settings: website_id={website_id}")
        return settings

    def get_or_create_settings(
        self,
        website_id: int,
        user_email: str
    ) -> AlertSettings:
        """
        Get or create alert settings for a website.

        Args:
            website_id: Website ID
            user_email: User's email for alerts

        Returns:
            AlertSettings object
        """
        try:
            settings = self.db.query(AlertSettings).filter(
                AlertSettings.website_id == website_id
            ).first()

            if not settings:
                settings = AlertSettings(
                    website_id=website_id,
                    spike_threshold=2.0,  # Default 200%
                    email_enabled=True,
                    alert_email=user_email
                )
                self.db.add(settings)
                self.db.commit()
                self.db.refresh(settings)
                logger.info(f"Created alert settings: website_id={website_id}")

            return settings

        except Exception as e:
            self.db.rollback()
            logger.error(f"Error getting/creating alert settings: {e}", exc_info=True)
            raise

    def update_settings(
        self,
        website_id: int,
        spike_threshold: float,
        email_enabled: bool,
        drop_enabled: Optional[bool] = None,
        webhook_url: Optional[str] = None,
        change_webhook: bool = False,
    ) -> Optional[AlertSettings]:
        """
        Update alert settings for a website.

        Args:
            website_id: Website ID
            spike_threshold: New threshold multiplier
            email_enabled: Whether to send email alerts

        Returns:
            Updated AlertSettings object or None on error
        """
        try:
            settings = self.db.query(AlertSettings).filter(
                AlertSettings.website_id == website_id
            ).first()

            if not settings:
                # Create it. Returning None here made the endpoint answer 404
                # "Settings not found" for any website whose settings had
                # never been read, since the GET is what creates the row. So
                # saving worked only if you had loaded the page first, and not
                # at all through the API.
                settings = self._create_default_settings(website_id)
                if not settings:
                    return None

            settings.spike_threshold = spike_threshold
            settings.email_enabled = email_enabled
            # Left as they are when the caller did not mention them: a client
            # written before these existed must not switch one off by saving.
            if drop_enabled is not None:
                settings.drop_enabled = drop_enabled
            if change_webhook:
                settings.webhook_url = webhook_url or None
            self.db.commit()
            self.db.refresh(settings)

            logger.info(f"Alert settings updated: website_id={website_id}")
            return settings

        except Exception as e:
            self.db.rollback()
            logger.error(f"Error updating alert settings: {e}", exc_info=True)
            return None
