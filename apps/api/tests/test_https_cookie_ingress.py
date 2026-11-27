import pytest
from starlette.requests import Request

from app.core.config import settings
from app.core import request_client
from app.routers.auth import logout


@pytest.mark.parametrize(("peer", "real_ip", "scheme", "edge", "upstream", "trusted", "secure"), [
    ("172.19.0.4", "192.0.2.18", "http", "http", "", "", False),
    ("172.19.0.4", "192.0.2.31", "http", "http", "https", "192.0.2.31", True),
    ("172.19.0.4", "192.0.2.18", "http", "http", "https", "192.0.2.31", False),
    ("192.0.2.31", "192.0.2.31", "http", "https", "https", "192.0.2.31", False),
    ("172.19.0.4", "192.0.2.31", "http", "http", "https,http", "192.0.2.31", False),
    ("172.19.0.4", "192.0.2.18", "http", "https", "", "", True),
    ("192.0.2.18", "", "https", "", "", "", True),
])
def test_secure_transport_does_not_trust_client_forwarding(
    monkeypatch, peer, real_ip, scheme, edge, upstream, trusted, secure,
):
    monkeypatch.setattr(request_client, "_trusted_proxy_ips", lambda _peer: {"172.19.0.4"})
    monkeypatch.setattr(settings, "kmvms_tls_proxy_ips", trusted)
    request = Request({
        "type": "http", "scheme": scheme, "path": "/auth/logout", "client": (peer, 12345),
        "headers": [(b"host", b"synthetic.test"), (b"x-real-ip", real_ip.encode()),
                    (b"x-kmvms-edge-proto", edge.encode()), (b"x-kmvms-upstream-proto", upstream.encode()),
                    (b"x-forwarded-proto", b"https")],
    })
    assert request_client.request_is_https(request) is secure
    assert ("; Secure" in logout(request).headers["set-cookie"]) is secure
