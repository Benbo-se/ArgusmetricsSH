"""Blocking rules: what a rule may say, and whether a request matches one (#221).

A rule keeps traffic out of one website's statistics from the moment it is
made: the office, a developer's connection, a spam referrer, a country the
site does not serve, the staging host. A matching request is not stored at
all. That is different from hosting traffic, which is stored with a label and
can be counted again: here the owner has said in so many words that they do
not want it.

Matching is plain Python on a handful of rules that arrive with the website
(see website_lookup.resolve_tracking_code), so it costs recording no query.
"""
import ipaddress
import logging
import re
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models.block_rule import KINDS, BlockRule
from app.services.country_names import COUNTRY_NAMES
from app.services.goals_service import normalise_path_pattern
from app.services.visitor_dimensions import normalise_hostname

logger = logging.getLogger(__name__)

#: Rules one website can hold. Every pageview is compared with all of them.
MAX_PER_WEBSITE = 100

#: The widest range a rule may cover. Wider than this is not an office, it is
#: a slip of the keyboard that would empty the dashboard.
MIN_PREFIX = {4: 8, 6: 16}

#: (id, kind, value): a rule as recording sees it.
Rule = Tuple[int, str, str]

#: What the form calls each kind, and what the debug console calls it.
KIND_LABELS: Dict[str, str] = {
    "ip": "IP address",
    "country": "Country",
    "path": "Page",
    "referrer": "Referrer",
    "hostname": "Hostname",
}


def _host_of(value: str) -> Optional[str]:
    """The host in whatever was typed or sent: a URL, a host, a host with a
    port or a path. Lowercase, without a leading www."""
    value = (value or "").strip().lower()
    if not value:
        return None
    try:
        host = urlparse(value if "//" in value else "//" + value).hostname
    except ValueError:
        return None
    host = normalise_hostname(host)
    if host and host.startswith("www."):
        host = host[4:]
    return host or None


def normalise(kind: str, value: str) -> str:
    """A rule's value as it is stored. Raises ValueError with a sentence for
    the person typing, which is what the form shows when it refuses."""
    value = (value or "").strip()
    if kind not in KINDS:
        raise ValueError("A rule is one of: " + ", ".join(KINDS))
    if not value:
        raise ValueError("A rule needs something to match")

    if kind == "ip":
        try:
            network = ipaddress.ip_network(value, strict=False)
        except ValueError:
            raise ValueError(
                "That is not an address or a range. Write 203.0.113.7 or 203.0.113.0/24"
            ) from None
        if network.prefixlen < MIN_PREFIX[network.version]:
            raise ValueError(
                f"That range is too wide. The widest a rule takes is /{MIN_PREFIX[network.version]}"
            )
        if network.prefixlen == network.max_prefixlen:
            return str(network.network_address)
        return str(network)

    if kind == "country":
        code = value.upper()
        if code not in COUNTRY_NAMES:
            raise ValueError("A country is its two-letter code, like SE or US")
        return code

    if kind == "path":
        return normalise_path_pattern(value)

    host = _host_of(value)
    if not host:
        raise ValueError("That is not a hostname. Write it like example.com")
    return host


def _path_regex(pattern: str) -> "re.Pattern[str]":
    return re.compile(".*".join(re.escape(part) for part in pattern.split("*")), re.DOTALL)


def _page(path: Optional[str]) -> Optional[str]:
    """The path as a page goal compares it: no query, no trailing slash."""
    page = (path or "").partition("?")[0].partition("#")[0]
    if len(page) > 1:
        page = page.rstrip("/") or "/"
    return page if page.startswith("/") else None


def matching_rule(
    rules: Sequence[Rule],
    *,
    ip: Optional[str] = None,
    country: Optional[Callable[[], Optional[str]]] = None,
    path: Optional[str] = None,
    referrer: Optional[str] = None,
    hostname: Optional[str] = None,
) -> Optional[Rule]:
    """The first rule this request matches, or None.

    Whatever the request does not carry cannot match: an event has no page,
    so a page rule says nothing about it. `country` is a function because
    finding a country is a lookup, and it is only made for a website that has
    a country rule.

    A rule that cannot be read (a value written by hand into the table) is
    skipped. It must never cost a visit.
    """
    if not rules:
        return None

    address = None
    if ip:
        try:
            address = ipaddress.ip_address(ip)
        except ValueError:
            address = None
    page = _page(path)
    referrer_host = _host_of(referrer) if referrer else None
    host = normalise_hostname(hostname) if hostname else None
    country_code: Optional[str] = None
    country_asked = False

    for rule in rules:
        _, kind, value = rule
        try:
            if kind == "ip":
                if address is not None:
                    network = ipaddress.ip_network(value, strict=False)
                    if address.version == network.version and address in network:
                        return rule
            elif kind == "country":
                if country is not None:
                    if not country_asked:
                        country_code = country()
                        country_asked = True
                    if country_code and country_code.upper() == value:
                        return rule
            elif kind == "path":
                if page is not None and _path_regex(value).fullmatch(page):
                    return rule
            elif kind == "referrer":
                if referrer_host and (
                    referrer_host == value or referrer_host.endswith("." + value)
                ):
                    return rule
            elif kind == "hostname":
                if host and host == value:
                    return rule
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Unreadable block rule {rule!r}: {e}")
    return None


def describe(rule: Rule) -> str:
    """One line for the debug console: "Blocked by your rule: Country SE"."""
    _, kind, value = rule
    return f"Blocked by your rule: {KIND_LABELS.get(kind, kind)} {value}"


def note_hit(db: Session, rule: Rule, website_id: int) -> None:
    """Count one request against a rule. The caller commits."""
    db.execute(
        text("SELECT argus_note_block_hit(:rule, :website)"),
        {"rule": rule[0], "website": website_id},
    )


def as_rules(raw: Optional[Iterable]) -> Tuple[Rule, ...]:
    """The resolver's JSON array as rules. Anything misshapen is left out."""
    rules: List[Rule] = []
    for item in raw or ():
        try:
            rule_id, kind, value = item
            rules.append((int(rule_id), str(kind), str(value)))
        except (TypeError, ValueError):
            continue
    return tuple(rules)


# ---------------------------------------------------------------------------
# The settings page
# ---------------------------------------------------------------------------

def list_rules(db: Session, website_id: int) -> List[Dict]:
    rows = (
        db.query(BlockRule)
        .filter(BlockRule.website_id == website_id)
        .order_by(BlockRule.id)
        .all()
    )
    return [as_dict(row) for row in rows]


def as_dict(row: BlockRule) -> Dict:
    return {
        "id": row.id,
        "website_id": row.website_id,
        "kind": row.kind,
        "value": row.value,
        "label": (
            f"{COUNTRY_NAMES.get(row.value, row.value)} ({row.value})"
            if row.kind == "country" else row.value
        ),
        "hits": int(row.hits or 0),
        "history_labelled": int(row.history_labelled or 0),
        "last_hit_at": row.last_hit_at,
        "created_at": row.created_at,
    }


#: The kinds a rule can apply to what is already stored. An address cannot:
#: none is ever stored, so there is nothing to compare it with.
HISTORY_KINDS = ("country", "path", "referrer", "hostname")


def rule_label(rule_id: int) -> str:
    """The traffic_class a rule writes on the rows it labels."""
    return f"rule:{int(rule_id)}"


def _stored_match(kind: str, value: str):
    """The rule as a condition on stored pageviews: the same comparison
    matching_rule makes on a request, in SQL."""
    from sqlalchemy import func, or_

    from app.models.pageview import Pageview
    from app.services.funnel_stats import PAGE, like_pattern

    if kind == "country":
        return Pageview.country == value
    if kind == "path":
        return PAGE.like(like_pattern(value), escape="\\")
    if kind == "hostname":
        return Pageview.hostname == value
    if kind == "referrer":
        host = func.lower(func.substring(
            Pageview.referrer, r"^[A-Za-z][A-Za-z0-9+.-]*://(?:www\.)?([^/:?#]+)"
        ))
        escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return or_(host == value, host.like("%." + escaped, escape="\\"))
    raise ValueError(f"A rule on {kind} cannot apply to what is stored")


def label_history(db: Session, rule: BlockRule) -> int:
    """Label the matching pageviews already stored, so they are left out.

    Only rows nothing has labelled yet: a crawler's row keeps its hosting
    label. The caller has checked who is asking and commits; this needs a
    context that may update pageviews, which only a job has.
    """
    from app.models.pageview import Pageview

    if rule.kind not in HISTORY_KINDS:
        return 0
    result = db.query(Pageview).filter(
        Pageview.website_id == rule.website_id,
        Pageview.traffic_class.is_(None),
        _stored_match(rule.kind, rule.value),
    ).update({Pageview.traffic_class: rule_label(rule.id)}, synchronize_session=False)
    return int(result or 0)


def unlabel_history(db: Session, rule: BlockRule) -> int:
    """Take a rule's label off again: its rows count as they did before."""
    from app.models.pageview import Pageview

    result = db.query(Pageview).filter(
        Pageview.website_id == rule.website_id,
        Pageview.traffic_class == rule_label(rule.id),
    ).update({Pageview.traffic_class: None}, synchronize_session=False)
    return int(result or 0)


def has_room(db: Session, website_id: int) -> bool:
    held = db.query(BlockRule.id).filter(BlockRule.website_id == website_id).count()
    return held < MAX_PER_WEBSITE


def find(db: Session, website_id: int, kind: str, value: str) -> Optional[BlockRule]:
    return db.query(BlockRule).filter(
        BlockRule.website_id == website_id,
        BlockRule.kind == kind,
        BlockRule.value == value,
    ).first()
