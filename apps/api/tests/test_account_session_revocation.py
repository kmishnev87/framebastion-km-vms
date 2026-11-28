"""Account changes fence access and derived media without touching other accounts."""
import importlib.util
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, Request
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import create_access_token, hash_password
from app.core.user_sessions import account_session_generation
from app.routers import auth, users
from app.models.user import User
from app.schemas.auth import LoginRequest
from app.schemas.user import UserUpdateRequest
from app.services.media_tokens import create_media_token, validate_media_token
from test_stage14_auth_identity import authenticate, identity_db, user
from test_stage14_history_large_totals_postgres import history_database


RESOURCE = {"camera_id": 7}
OLD_PASSWORD = "synthetic-initial-password"
NEW_PASSWORD = "synthetic-replacement-password"


@pytest.fixture
def accounts(identity_db, monkeypatch):
    monkeypatch.setattr(auth, "create_event", lambda **_: None)
    monkeypatch.setattr(users, "create_event", lambda **_: None)
    db = identity_db
    owner = user(db, name="lab-owner", role="owner")
    target = user(db, name="lab-target", role="operator")
    target.password_hash = hash_password(OLD_PASSWORD)
    db.commit()
    request = Request({"type": "http", "headers": [], "client": ("192.0.2.9", 4000)})
    return db, owner, target, request


def log_in(db, target, request, password):
    return auth._authenticate_login(
        LoginRequest(username=target.username, password=password),
        request, db, SimpleNamespace(failed=True),
    ).access_token


def denied(call):
    with pytest.raises(HTTPException) as error:
        call()
    assert error.value.status_code == 401


def test_reset_rejects_previous_web_and_apk_tokens_and_all_media_scopes(accounts):
    db, owner, target, request = accounts
    # The original installation has no account-specific marker.
    assert account_session_generation(target.id) is None
    tokens = [log_in(db, target, request, OLD_PASSWORD) for _ in range(2)]
    stale_actor = authenticate(db, tokens[0])
    scopes = ("live", "chronology", "recording", "chronology-download", "archive-export-download", "talk")
    grants = {scope: create_media_token(user=stale_actor, scope=scope, resource=RESOURCE)[0]
              for scope in scopes}
    for scope, grant in grants.items():
        assert validate_media_token(db, token=grant, scope=scope, resource=RESOURCE,
                                    permission="view_live").id == target.id
    other_token = create_access_token(owner.username, user_id=owner.id)

    users.update_user(target.id, UserUpdateRequest(password=NEW_PASSWORD), request, db, owner)
    for token in tokens:
        denied(lambda: authenticate(db, token))
    for scope, grant in grants.items():
        denied(lambda: validate_media_token(db, token=grant, scope=scope, resource=RESOURCE,
                                            permission="view_live"))
    denied(lambda: log_in(db, target, request, OLD_PASSWORD))
    assert authenticate(db, other_token).id == owner.id
    fresh = authenticate(db, log_in(db, target, request, NEW_PASSWORD))
    fresh_grant, _ = create_media_token(user=fresh, scope="live", resource=RESOURCE)
    assert validate_media_token(db, token=fresh_grant, scope="live", resource=RESOURCE,
                                permission="view_live").id == target.id


def test_simultaneous_media_derivation_inherits_the_revoked_generation(accounts):
    db, owner, target, request = accounts
    old = create_access_token(target.username, user_id=target.id)
    in_flight = authenticate(db, old)
    users.update_user(target.id, UserUpdateRequest(password=NEW_PASSWORD), request, db, owner)
    late_grant, _ = create_media_token(user=in_flight, scope="live", resource=RESOURCE)
    denied(lambda: validate_media_token(db, token=late_grant, scope="live", resource=RESOURCE,
                                        permission="view_live"))


def test_reenable_does_not_restore_previous_sessions_or_revoke_other_users(accounts):
    db, owner, target, request = accounts
    old = log_in(db, target, request, OLD_PASSWORD)
    untouched = create_access_token(owner.username, user_id=owner.id)
    users.update_user(target.id, UserUpdateRequest(is_active=False), request, db, owner)
    denied(lambda: authenticate(db, old))
    users.update_user(target.id, UserUpdateRequest(is_active=True), request, db, owner)
    denied(lambda: authenticate(db, old))
    assert authenticate(db, untouched).id == owner.id
    assert authenticate(db, log_in(db, target, request, OLD_PASSWORD)).id == target.id


def test_losing_manage_settings_rotates_only_the_affected_account_generation(accounts):
    db, owner, target, request = accounts
    users.update_user(target.id, UserUpdateRequest(role="admin"), request, db, owner)
    previous = account_session_generation(target.id)
    owner_generation = account_session_generation(owner.id)
    users.update_user(target.id, UserUpdateRequest(role="operator"), request, db, owner)
    assert account_session_generation(target.id) not in {None, previous}
    assert account_session_generation(owner.id) == owner_generation
    assert authenticate(db, log_in(db, target, request, OLD_PASSWORD)).role == "operator"


def test_failed_revocation_does_not_change_password_or_active_flag(accounts, monkeypatch):
    db, owner, target, request = accounts
    old = log_in(db, target, request, OLD_PASSWORD)

    def unavailable(*_, **__):
        raise PermissionError("synthetic read-only mount")

    monkeypatch.setattr(users, "account_session_generation", unavailable)
    with pytest.raises(HTTPException) as error:
        users.update_user(target.id, UserUpdateRequest(password=NEW_PASSWORD, is_active=False), request, db, owner)
    assert error.value.status_code == 503
    assert authenticate(db, old).is_active
    assert authenticate(db, log_in(db, target, request, OLD_PASSWORD)).id == target.id


def test_own_password_change_revokes_the_current_web_session(accounts):
    db, owner, _, request = accounts
    owner.password_hash = hash_password(OLD_PASSWORD)
    db.commit()
    old = log_in(db, owner, request, OLD_PASSWORD)
    users.update_user(owner.id, UserUpdateRequest(current_password=OLD_PASSWORD, password=NEW_PASSWORD),
                      request, db, authenticate(db, old))
    denied(lambda: authenticate(db, old))
    assert authenticate(db, log_in(db, owner, request, NEW_PASSWORD)).id == owner.id


def test_recovery_checks_the_same_revocation_without_a_database(accounts, monkeypatch):
    db, owner, target, request = accounts
    path = Path(__file__).resolve().parents[3] / "apps/update-control-plane/control_plane.py"
    spec = importlib.util.spec_from_file_location("chapter14_session_control", path)
    control = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(control)
    monkeypatch.setattr(control, "JWT_SECRET", settings.jwt_secret)
    monkeypatch.setattr(control, "MAINTENANCE_CONTROL_ROOT", Path(settings.maintenance_control_root))
    old = log_in(db, target, request, OLD_PASSWORD)
    assert control.decode_jwt(old)["uid"] == target.id
    users.update_user(target.id, UserUpdateRequest(password=NEW_PASSWORD), request, db, owner)
    with pytest.raises(control.ContractError, match="bearer_session_expired"):
        control.decode_jwt(old)
    assert control.decode_jwt(log_in(db, target, request, NEW_PASSWORD))["uid"] == target.id
    untouched = create_access_token(owner.username, user_id=owner.id)
    assert control.decode_jwt(untouched)["uid"] == owner.id


def test_old_password_cannot_race_into_a_new_postgres_generation(history_database, monkeypatch):
    db_engine = history_database
    with Session(db_engine) as db:
        db.add_all([
            User(id=1, username="synthetic-owner", role="owner", is_active=True,
                 password_hash=hash_password(NEW_PASSWORD)),
            User(id=2, username="synthetic-operator", role="operator", is_active=True,
                 password_hash=hash_password(OLD_PASSWORD)),
        ])
        db.commit()
    checked, released, reset_started = Event(), Event(), Event()
    request = Request({"type": "http", "headers": [], "client": ("192.0.2.10", 4001)})
    verify = auth.verify_password

    def pausing_verify(password, stored):
        result = verify(password, stored)
        if password == OLD_PASSWORD and result:
            checked.set()
            assert released.wait(8)
        return result

    monkeypatch.setattr(auth, "verify_password", pausing_verify)

    def login_old():
        with Session(db_engine) as db:
            return log_in(db, db.get(User, 2), request, OLD_PASSWORD)

    def reset():
        with Session(db_engine) as db:
            reset_started.set()
            return users.update_user(2, UserUpdateRequest(password=NEW_PASSWORD), request, db, db.get(User, 1))

    with ThreadPoolExecutor(max_workers=2) as pool:
        old = pool.submit(login_old)
        try:
            assert checked.wait(5)
            changed = pool.submit(reset)
            assert reset_started.wait(5)
            with pytest.raises(FutureTimeout):
                changed.result(timeout=.2)
        finally:
            released.set()
        obsolete = old.result(timeout=8)
        changed.result(timeout=8)
    with Session(db_engine) as db:
        denied(lambda: authenticate(db, obsolete))
        target = db.get(User, 2)
        denied(lambda: log_in(db, target, request, OLD_PASSWORD))
        assert authenticate(db, log_in(db, target, request, NEW_PASSWORD)).id == 2
