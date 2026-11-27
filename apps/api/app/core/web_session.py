"""Browser credentials: a scoped HttpOnly cookie and a separate request proof."""
import hashlib
import hmac
from urllib.parse import urlsplit

from app.core.config import settings
from app.core.request_client import request_is_https

WEB_SESSION_PATH = "/api/"
WEB_SESSION_HEADER = "x-kmvms-web-session"
WEB_MODE_HEADER = "x-kmvms-web-mode"


def web_cookie_name() -> str:
    namespace = hashlib.sha256(("web-cookie:" + settings.jwt_secret).encode()).hexdigest()[:16]
    return "kmvms_web_" + namespace


def web_session_proof(token: str) -> str:
    # The JavaScript client can prove this browser session but cannot present
    # this value as a Bearer credential or reconstruct the HttpOnly cookie.
    return "ws_" + hmac.new(settings.jwt_secret.encode(), ("web-session:" + token).encode(), "sha256").hexdigest()


def has_web_session_proof(request, token: str) -> bool:
    value = request.headers.get(WEB_SESSION_HEADER, "")
    return value.isascii() and len(value) == 67 and hmac.compare_digest(value, web_session_proof(token))


def browser_event_watch_scope(request) -> str | None:
    """A name for local tab coordination, not an authentication credential."""
    if request is None or request.headers.get("authorization"):
        return None
    token = request.cookies.get(web_cookie_name(), "")
    if not token or not has_web_session_proof(request, token):
        return None
    return hmac.new(settings.jwt_secret.encode(), ("browser-event-watch:" + token).encode(), "sha256").hexdigest()


def same_browser_origin(request) -> bool:
    scheme = "https" if request_is_https(request) else "http"
    try:
        origin = urlsplit(request.headers.get("origin", ""))
        host = urlsplit(f"{scheme}://{request.headers.get('host', '')}")
        default_port = 443 if scheme == "https" else 80
        return (origin.scheme == scheme and bool(origin.hostname) and origin.hostname == host.hostname
                and (origin.port or default_port) == (host.port or default_port)
                and not origin.username and not origin.password and not origin.path
                and not origin.query and not origin.fragment)
    except ValueError:
        return False
