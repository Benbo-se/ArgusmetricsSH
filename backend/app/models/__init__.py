"""
SQLAlchemy models package.

All models are imported here for easy access and to ensure they're
registered with SQLAlchemy's metadata. IMPORTANT: every model module must be
imported here — Base.metadata (used by create_all and Alembic) only knows
about tables whose modules have been imported.
"""
from app.models.user import User
from app.models.session import Session
from app.models.website import Website
from app.models.pageview import Pageview
from app.models.custom_event import CustomEvent
from app.models.goal import Goal, GoalConversion
from app.models.funnel import Funnel, FunnelEvent
from app.models.api_token import ApiToken
from app.models.alert_settings import AlertSettings
from app.models.website_member import WebsiteMember, MemberRole, MemberStatus
from app.models.ecommerce_event import EcommerceEvent
from app.models.ecommerce_transaction import EcommerceTransaction
from app.models.used_magic_token import UsedMagicToken
from app.models.email_log import EmailLog
from app.models.job_run import JobRun
from app.models.ip_country_range import IpCountryRange
from app.models.hosting_network_range import HostingNetworkRange
from app.models.waitlist import WaitlistEntry
from app.models.account_invitation import AccountInvitation
from app.models.account_usage import AccountUsage
from app.models.annotation import Annotation
from app.models.block_rule import BlockRule
from app.models.two_factor_recovery_code import TwoFactorRecoveryCode
from app.models.web_vital import WebVital
from app.models.account_token import AccountToken
from app.models.ecommerce_item import EcommerceItem

__all__ = [
    "User",
    "JobRun",
    "IpCountryRange",
    "HostingNetworkRange",
    "WaitlistEntry",
    "AccountInvitation",
    "AccountUsage",
    "Annotation",
    "BlockRule",
    "TwoFactorRecoveryCode",
    "WebVital",
    "AccountToken",
    "EcommerceItem",
    "Session",
    "Website",
    "Pageview",
    "CustomEvent",
    "Goal",
    "GoalConversion",
    "Funnel",
    "FunnelEvent",
    "ApiToken",
    "AlertSettings",
    "WebsiteMember",
    "MemberRole",
    "MemberStatus",
    "EcommerceEvent",
    "EcommerceTransaction",
    "UsedMagicToken",
    "EmailLog",
]
