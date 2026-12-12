"""Posting an alert to an address the owner chose (#217).

One JSON document per alert, with a `text` field that reads as a sentence, so
the same address works for a chat channel's incoming webhook and for a
program of the owner's own.

The address comes from a user and the request is made by this server, from
inside whatever network it runs in. So the request only ever goes to the
public internet:

  - https only, no credentials in the address
  - the name is resolved here, every address it resolves to has to be a
    public one, and the connection is made to the address that was checked,
    not to the name again. Resolving twice is how a name that answers
    "public" the first time and "10.0.0.5" the second gets through.
  - a redirect is not followed. It would be a second address nobody checked.
  - five seconds, and the answer's body is not read beyond its first bytes.
"""
import http.client
import ipaddress
import json
import logging
import socket
import ssl
from typing import Dict, List, Tuple
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

MAX_URL_LENGTH = 500
TIMEOUT_SECONDS = 5
USER_AGENT = "Argusmetrics-Webhook/1"


class WebhookRefused(ValueError):
    """The address is not one an alert may be sent to. The message is a
    sentence for the person who typed it."""


def _is_public(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    return ip.is_global and not ip.is_multicast


def normalise_url(url: str) -> str:
    """The address as it is stored. Raises WebhookRefused.

    Only what can be judged without the network: that a name resolves, and to
    where, is checked when something is sent, because that can change.
    """
    url = (url or "").strip()
    if not url:
        raise WebhookRefused("A webhook needs an address")
    if len(url) > MAX_URL_LENGTH:
        raise WebhookRefused(f"That address is longer than {MAX_URL_LENGTH} characters")
    if any(ch.isspace() or not ch.isprintable() for ch in url):
        raise WebhookRefused("An address cannot contain spaces")
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port  # raises on a port that is not a number
    except ValueError:
        raise WebhookRefused("That is not a web address") from None
    if parts.scheme.lower() != "https":
        raise WebhookRefused("A webhook address starts with https://")
    if not host:
        raise WebhookRefused("That is not a web address")
    if parts.username or parts.password:
        raise WebhookRefused("Leave the user name and password out of the address")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if "." not in host:
            raise WebhookRefused("A webhook has to be on the public internet") from None
    else:
        if not _is_public(host):
            raise WebhookRefused("A webhook has to be on the public internet")
    return parts._replace(fragment="").geturl()


def _resolve(host: str, port: int) -> List[str]:
    """Every address the name resolves to. All of them public, or refused."""
    try:
        found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError):
        raise WebhookRefused("That name does not resolve to an address") from None
    addresses = []
    for info in found:
        address = info[4][0]
        if not _is_public(address):
            raise WebhookRefused("That name resolves to an address that is not on the public internet")
        if address not in addresses:
            addresses.append(address)
    if not addresses:
        raise WebhookRefused("That name does not resolve to an address")
    return addresses


class _PinnedConnection(http.client.HTTPSConnection):
    """An HTTPS connection to one address that was already checked, with the
    certificate still verified against the name."""

    def __init__(self, host: str, port: int, address: str):
        super().__init__(host, port, timeout=TIMEOUT_SECONDS,
                         context=ssl.create_default_context())
        self._address = address

    def connect(self) -> None:
        sock = socket.create_connection((self._address, self.port), timeout=self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def post_json(url: str, payload: Dict) -> Tuple[bool, str]:
    """Send one document. Returns whether it was accepted and a sentence
    about what happened, for the log and for the "send a test" button.

    Never raises: an alert that cannot be delivered must not stop the job
    that was sending it.
    """
    try:
        url = normalise_url(url)
        parts = urlsplit(url)
        port = parts.port or 443
        address = _resolve(parts.hostname, port)[0]
    except WebhookRefused as refused:
        return False, str(refused)

    target = parts.path or "/"
    if parts.query:
        target += "?" + parts.query
    body = json.dumps(payload, default=str).encode("utf-8")
    connection = _PinnedConnection(parts.hostname, port, address)
    try:
        connection.request(
            "POST", target, body=body,
            headers={
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
                "Content-Length": str(len(body)),
            },
        )
        response = connection.getresponse()
        response.read(1024)
        status = response.status
    except ssl.SSLError:
        return False, "The address did not present a certificate that could be verified"
    except (OSError, http.client.HTTPException) as e:
        logger.info(f"Webhook to {parts.hostname} failed: {e.__class__.__name__}")
        return False, "The address did not answer within five seconds"
    finally:
        connection.close()

    if 200 <= status < 300:
        return True, f"Delivered. The address answered {status}."
    if 300 <= status < 400:
        return False, f"The address answered {status}, a redirect, which is not followed"
    return False, f"The address answered {status}"
