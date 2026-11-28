"""Exercise the real browser and native routes on a synthetic isolated account."""
import importlib.util
from pathlib import Path

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.core.security import hash_password
from app.core.web_session import web_cookie_name
from app.db.session import get_db
from app.models.user import User
from app.routers import auth, deps


@pytest.fixture
def webapp(monkeypatch):
    monkeypatch.setattr(auth, "create_event", lambda **_: None)
    monkeypatch.setattr(deps, "audit_security_denied", lambda **_: None)
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    User.__table__.create(engine)
    with Session(engine) as seed:
        seed.add(User(id=71, username="test-browser", role="owner", is_active=True,
                      password_hash=hash_password("synthetic-web-password")))
        seed.commit()
    app = FastAPI()

    def isolated_db():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_db] = isolated_db
    app.include_router(auth.router, prefix="/api")

    @app.patch("/api/write")
    def write(user=Depends(deps.get_current_user)):
        return {"id": user.id}

    yield app
    engine.dispose()


CREDS = {"username": "test-browser", "password": "synthetic-web-password"}


@pytest.mark.parametrize("origin", ["http://web.test:8095", "https://web.test"])
def test_browser_session_is_httponly_and_needs_its_request_proof(webapp, origin):
    with TestClient(webapp, base_url=origin) as client:
        login_headers = {"X-KMVMS-Web-Mode": "cookie", "Origin": origin}
        result = client.post("/api/auth/login", json=CREDS, headers=login_headers)
        assert result.status_code == 200
        assert "access_token" not in result.json()
        assert "; HttpOnly" in result.headers["set-cookie"]
        assert "; SameSite=strict" in result.headers["set-cookie"]
        assert ("; Secure" in result.headers["set-cookie"]) is origin.startswith("https:")
        assert "Path=/api/" in result.headers["set-cookie"]
        marker = result.json()["web_session"]
        cookie = client.cookies.get(web_cookie_name())
        assert client.get("/api/auth/me").status_code == 401
        assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {cookie}"}).status_code == 401
        assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {marker}"}).status_code == 401
        authorized = {"X-KMVMS-Web-Session": marker, "Origin": origin}
        info = client.get("/api/auth/me", headers=authorized).json()
        assert info["id"] == 71
        scope = info["event_watch_scope"]
        assert len(scope) == 64 and scope not in (cookie, marker)
        assert client.get("/api/auth/me", headers=authorized).json()["event_watch_scope"] == scope
        assert client.patch("/api/write", headers={**authorized, "Origin": "https://other.test"}).status_code == 403
        assert client.patch("/api/write", headers=authorized).json()["id"] == 71
        assert client.post("/api/auth/logout").status_code == 403
        assert client.post("/api/auth/logout", headers=authorized).status_code == 204
        assert client.get("/api/auth/me", headers=authorized).status_code == 401


def test_apk_bearer_unchanged_and_legacy_web_can_exchange_once(webapp):
    origin = "http://web.test:8095"
    with TestClient(webapp, base_url=origin) as client:
        denied = client.post("/api/auth/login", json=CREDS,
                             headers={"X-KMVMS-Web-Mode": "cookie", "Origin": "http://web.test:5050"})
        assert denied.status_code == 403
        result = client.post("/api/auth/login", json=CREDS)
        assert "set-cookie" not in result.headers
        token = result.json()["access_token"]
        native = {"Authorization": f"Bearer {token}"}
        assert client.patch("/api/write", headers=native).json()["id"] == 71
        upgraded = client.post("/api/auth/web-session", headers={**native, "Origin": origin,
                               "X-KMVMS-Web-Mode": "cookie", "X-KMVMS-Web-Persistent": "1"})
        assert upgraded.status_code == 200 and "access_token" not in upgraded.json()
        assert upgraded.json()["expires_at"] is not None
        assert client.get("/api/auth/me", headers={"X-KMVMS-Web-Session": upgraded.json()["web_session"]}).status_code == 200
        native_profile = client.get("/api/auth/me", headers=native)
        assert native_profile.status_code == 200 and native_profile.json()["event_watch_scope"] is None


def test_separate_cookie_sessions_of_the_same_user_get_different_tab_scopes(webapp):
    origin = "http://web.test:8088"
    with TestClient(webapp, base_url=origin) as first, TestClient(webapp, base_url=origin) as second:
        values = []
        proofs = []
        for client in (first, second):
            login = client.post("/api/auth/login", json=CREDS, headers={"X-KMVMS-Web-Mode": "cookie", "Origin": origin})
            assert login.status_code == 200
            proof = login.json()["web_session"]
            proofs.append(proof)
            values.append(client.get("/api/auth/me", headers={"X-KMVMS-Web-Session": proof}).json()["event_watch_scope"])
        assert len(set(values)) == 2
        assert first.post("/api/auth/logout", headers={"X-KMVMS-Web-Session": proofs[0]}).status_code == 204
        assert first.get("/api/auth/me", headers={"X-KMVMS-Web-Session": proofs[0]}).status_code == 401
        assert second.get("/api/auth/me", headers={"X-KMVMS-Web-Session": proofs[1]}).status_code == 200


def test_native_logout_revokes_only_the_login_that_called_it(webapp):
    with TestClient(webapp) as client:
        one = client.post("/api/auth/login", json=CREDS).json()["access_token"]
        two = client.post("/api/auth/login", json=CREDS).json()["access_token"]
        assert one != two
        first = {"Authorization": f"Bearer {one}"}
        second = {"Authorization": f"Bearer {two}"}
        assert client.post("/api/auth/logout", headers=first).status_code == 204
        assert client.post("/api/auth/logout", headers=first).status_code == 204
        assert client.get("/api/auth/me", headers=first).status_code == 401
        assert client.get("/api/auth/me", headers=second).status_code == 200


def test_recovery_uses_cookie_and_proof_during_api_outage(webapp, monkeypatch):
    path = Path(__file__).resolve().parents[3] / "apps/update-control-plane/control_plane.py"
    spec = importlib.util.spec_from_file_location("chapter14_web_control", path)
    control = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(control)
    monkeypatch.setattr(control, "JWT_SECRET", settings.jwt_secret)
    monkeypatch.setattr(control, "MAINTENANCE_CONTROL_ROOT", Path(settings.maintenance_control_root))
    with TestClient(webapp, base_url="http://web.test") as client:
        response = client.post("/api/auth/login", json=CREDS,
                               headers={"X-KMVMS-Web-Mode": "cookie", "Origin": "http://web.test"})
        cookie = client.cookies.get(web_cookie_name())
        headers = {"Cookie": f"{web_cookie_name()}={cookie}", "X-KMVMS-Web-Session": response.json()["web_session"]}
        assert control.bearer_claims(headers)["uid"] == 71
        with pytest.raises(control.ContractError, match="authorization_required"):
            control.bearer_claims({**headers, "X-KMVMS-Web-Session": "invalid"})
        with pytest.raises(control.ContractError, match="bearer_transport_invalid"):
            control.bearer_claims({"Authorization": f"Bearer {cookie}"})


def test_production_docs_routes_are_not_published():
    from app.main import app
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert path not in {getattr(route, "path", "") for route in app.routes}
    assert "paths" in app.openapi()
