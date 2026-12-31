"""Which addresses a browser may give for its pushes."""

from __future__ import annotations

from urllib.parse import urlsplit

# The browser vendors' push services, by host: a subscription's endpoint is a URL the browser hands over, and the
# notification service posts to it, so only these hosts are taken (anything else would let a client point it at an address of
# its choosing). Google's serves Chrome, Android, Samsung Internet and Opera; Apple's Safari on iPhone, iPad and Mac;
# Mozilla's Firefox; Microsoft's Edge.
PUSH_SERVICE_HOSTS = ("fcm.googleapis.com", "push.apple.com", "push.services.mozilla.com", "notify.windows.com")


def is_push_endpoint(endpoint: str) -> bool:
    """Whether an endpoint is an https URL on a known push service (the host or a subdomain of it, on the default port)."""
    try:
        parts = urlsplit(endpoint)
        port = parts.port
    except ValueError:
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.scheme != "https" or not host or port not in (None, 443) or parts.username or parts.password:
        return False
    return any(host == known or host.endswith("." + known) for known in PUSH_SERVICE_HOSTS)
