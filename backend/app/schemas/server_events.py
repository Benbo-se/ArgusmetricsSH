"""What a server may send to the event API (#211).

One schema for the three kinds of event, told apart by `type`, because a
server usually has a queue of mixed things to send and one request should be
able to carry them. Unknown fields are refused, not ignored: an integration
that writes `value` where `revenue` goes should hear about it the first time
it runs, not find a month of orders without amounts.
"""
import ipaddress
from decimal import Decimal
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.analytics import validate_event_properties
from app.schemas.ecommerce import EcommerceEventRequest

#: The most events one request may carry. Each is recorded on its own, so
#: this is what bounds how long a request can hold a worker.
MAX_EVENTS_PER_REQUEST = 100

#: Fields that mean something for one type only, by type. Anything set on an
#: event of another type is a mistake worth reporting.
_PAGEVIEW_ONLY = ("path", "referrer", "screen_width", "screen_height", "language", "hostname")
_EVENT_ONLY = ("name",)
_ECOMMERCE_ONLY = (
    "event_type", "event_name", "transaction_id", "revenue", "currency", "tax",
    "shipping", "product_id", "product_name", "product_category",
    "product_brand", "product_variant", "quantity", "price", "items",
)


class ServerEvent(BaseModel):
    """One event, sent by a server on a visitor's behalf."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["pageview", "event", "ecommerce"] = Field(
        ..., description="What happened: a page was viewed, something was done, or a shop event."
    )

    # The visitor. Both or neither.
    ip: Optional[str] = Field(
        None,
        description=(
            "The visitor's IP address, as your server saw it. Used for the "
            "country and the daily visitor hash, then discarded. Never stored."
        ),
        max_length=45,
    )
    user_agent: Optional[str] = Field(
        None,
        description="The visitor's User-Agent header, not your server's. Never stored.",
        max_length=1024,
    )

    # A pageview
    path: Optional[str] = Field(None, max_length=2048)
    referrer: Optional[str] = Field(None, max_length=2048)
    screen_width: Optional[int] = Field(None, ge=0, le=10000)
    screen_height: Optional[int] = Field(None, ge=0, le=10000)
    language: Optional[str] = Field(None, max_length=35)
    hostname: Optional[str] = Field(None, max_length=255)
    utm_source: Optional[str] = Field(None, max_length=255)
    utm_medium: Optional[str] = Field(None, max_length=255)
    utm_campaign: Optional[str] = Field(None, max_length=255)
    utm_content: Optional[str] = Field(None, max_length=255)
    utm_term: Optional[str] = Field(None, max_length=255)

    # A custom event
    name: Optional[str] = Field(None, min_length=1, max_length=500)

    # A shop event. The rules are EcommerceEventRequest's, checked below.
    event_type: Optional[str] = None
    event_name: Optional[str] = Field(None, max_length=255)
    transaction_id: Optional[str] = Field(None, max_length=255)
    revenue: Optional[Decimal] = None
    currency: Optional[str] = Field(None, min_length=3, max_length=3)
    tax: Optional[Decimal] = None
    shipping: Optional[Decimal] = None
    product_id: Optional[str] = Field(None, max_length=255)
    product_name: Optional[str] = Field(None, max_length=500)
    product_category: Optional[str] = Field(None, max_length=255)
    product_brand: Optional[str] = Field(None, max_length=255)
    product_variant: Optional[str] = Field(None, max_length=255)
    quantity: Optional[int] = None
    price: Optional[Decimal] = None
    items: Optional[List[Dict[str, Any]]] = Field(
        None, description="A purchase's order lines, as for the browser endpoint."
    )

    properties: Optional[Dict[str, Any]] = None

    @field_validator("properties")
    @classmethod
    def _bounded_properties(cls, v):
        return validate_event_properties(v)

    @field_validator("ip")
    @classmethod
    def _a_real_address(cls, v):
        if v is None:
            return None
        try:
            return str(ipaddress.ip_address(v.strip()))
        except ValueError:
            raise ValueError("ip must be an IPv4 or IPv6 address")

    @field_validator("user_agent")
    @classmethod
    def _not_blank(cls, v):
        return (v.strip() or None) if v is not None else None

    @model_validator(mode="after")
    def _fits_its_type(self):
        if (self.ip is None) != (self.user_agent is None):
            raise ValueError(
                "ip and user_agent go together: send both to tie the event to "
                "a visitor, or neither"
            )

        foreign = {
            "pageview": _EVENT_ONLY + _ECOMMERCE_ONLY,
            "event": _PAGEVIEW_ONLY + _ECOMMERCE_ONLY
            + ("utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term"),
            "ecommerce": _PAGEVIEW_ONLY + _EVENT_ONLY,
        }[self.type]
        stray = [f for f in foreign if getattr(self, f) is not None]
        if stray:
            raise ValueError(
                f"{', '.join(stray)} cannot be set on an event of type '{self.type}'"
            )

        if self.type == "pageview":
            if not self.path:
                raise ValueError("a pageview needs a path")
            if self.ip is None:
                # A pageview is a visit, and a visit without a visitor would
                # be counted as one more person every time.
                raise ValueError("a pageview needs the visitor's ip and user_agent")
        elif self.type == "event":
            if not self.name:
                raise ValueError("an event needs a name")
        else:
            if not self.event_type:
                raise ValueError("an ecommerce event needs an event_type")
            self.as_ecommerce()
        return self

    def as_ecommerce(self) -> EcommerceEventRequest:
        """This event under the rules the browser endpoint applies.

        Built through that schema so there is one set of rules for a shop
        event: which types exist, that a purchase carries a transaction id
        and an amount, how large an amount may be.
        """
        fields = {f: getattr(self, f) for f in _ECOMMERCE_ONLY}
        fields.update(
            properties=self.properties,
            utm_source=self.utm_source, utm_medium=self.utm_medium,
            utm_campaign=self.utm_campaign, utm_content=self.utm_content,
            utm_term=self.utm_term,
        )
        return EcommerceEventRequest(
            # The schema wants one, the server API has none: the website
            # comes from the token.
            tracking_code="00000000",
            **{k: v for k, v in fields.items() if v is not None},
        )


class ServerEventsRequest(BaseModel):
    """A batch of events for the website the token belongs to."""

    model_config = ConfigDict(extra="forbid")

    events: List[ServerEvent] = Field(..., min_length=1, max_length=MAX_EVENTS_PER_REQUEST)


class ServerEventResult(BaseModel):
    """What became of one event, in the order they were sent."""

    status: Literal["recorded", "skipped", "refused"]
    detail: Optional[str] = None


class ServerEventsResponse(BaseModel):
    recorded: int
    skipped: int
    refused: int
    results: List[ServerEventResult]
