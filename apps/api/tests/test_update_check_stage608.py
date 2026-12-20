import json
import sys
import urllib.error
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.endpoint_permissions import ENDPOINT_PERMISSIONS
from app.core.permissions import ROLE_ADMIN, ROLE_OPERATOR, ROLE_OWNER, ROLE_VIEWER, user_has_permission
from app.db.session import Base
from app.models.system_settings import SystemSettings
from app.models.user import User
from app.routers import settings as settings_router
from app.services.update_check import (
    UpdateCheckBlocked,
    build_update_status,
    compare_versions,
    get_trusted_apply_snapshot,
    read_installed_update_state,
    read_trusted_local_manifest,
    reset_update_check_cache_for_tests,
    run_startup_due_check,
    run_update_check,
    trusted_apply_snapshot_status,
)


class FakeRequest:
    headers = {}
    client = SimpleNamespace(host="127.0.0.1")


def sqlite_session(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'stage608.sqlite3'}")
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    return engine, Session()


def _seed(db):
    row = SystemSettings(id=1, system_initialized=True, created_at=datetime(2026, 6, 18, 3, 0, 0))
    db.merge(row)
    db.add(User(username="stage608_owner", full_name="Stage 608 Owner", password_hash="hash-value-not-exported", role=ROLE_OWNER, is_active=True))
    db.commit()


def _manifest(path: Path, **overrides):
    payload = {
        "schema_version": 1,
        "channel": "stable",
        "version": "6.0.8",
        "git_ref": "main",
        "commit": "abcdefabcdefabcdefabcdefabcdefabcdefabcd",
        "published_at": "2026-06-18T00:00:00Z",
        "title": "Update Status and Release Manifest API",
        "summary": "Adds read-only update status and trusted manifest check.",
        "release_notes_url": None,
        "breaking_changes": [],
        "requires_backup": False,
        "requires_manual_action": False,
        "requires_migration": False,
        "minimum_current_version": None,
        "artifacts": {"source": {"type": "github_tarball", "repo": "kmishnev87/framebastion-km-vms", "ref": "main"}},
    }
    payload.update(overrides)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _release_identity(path: Path, **overrides):
    payload = {
        "schema_version": 1,
        "product": "KM VMS",
        "version": "0.7.0",
        "title": "Installed release",
        "summary": "Installed release identity.",
        "source_kind": "github-release",
        "source_repo": "kmishnev87/framebastion-km-vms",
        "source_ref": "main",
        "commit_sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "installed_by": "test",
        "metadata_source": "official_update",
    }
    payload.update(overrides)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def clean_update_env(monkeypatch):
    reset_update_check_cache_for_tests()
    for name in [
        "KMVMS_UPDATE_MANIFEST_PATH",
        "KMVMS_UPDATE_MANIFEST_FORCE_LOCAL",
        "KMVMS_PUBLIC_RELEASE_MANIFEST_PATH",
        "KMVMS_PUBLIC_RELEASE_MANIFEST_URL",
        "KMVMS_PUBLIC_RELEASE_PROVIDER_MODE",
        "KMVMS_PUBLIC_RELEASE_PROVIDER",
        "KMVMS_PUBLIC_RELEASE_TIMEOUT_SECONDS",
        "KMVMS_UPDATE_CHANNEL_ID",
        "KMVMS_BUILD_METADATA_FILE",
        "KMVMS_BUILD_ID",
        "KMVMS_GIT_COMMIT",
        "KMVMS_BUILD_TIME",
        "KMVMS_INSTALL_SOURCE",
        "KMVMS_SOURCE_CHANNEL_ID",
        "KMVMS_APP_ROOT",
        "KM_VMS_APP_DIR",
    ]:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("KMVMS_UPDATE_MANIFEST_FORCE_LOCAL", "1")
    monkeypatch.setenv("KMVMS_PUBLIC_RELEASE_PROVIDER", "0")
    yield
    reset_update_check_cache_for_tests()


def test_missing_metadata_degrades_without_manifest_configuration(tmp_path, monkeypatch):
    _engine, db = sqlite_session(tmp_path)
    _seed(db)
    monkeypatch.setenv("KMVMS_APP_ROOT", str(tmp_path / "missing-root"))
    monkeypatch.setenv("KMVMS_PUBLIC_RELEASE_MANIFEST_PATH", str(tmp_path / "missing-public-release.json"))

    status = settings_router.system_update_status(db=db, current_user=object())

    assert status["status"] == "not_configured"
    assert status["installed"]["metadata_validity"] == "missing"
    assert status["can_apply_from_ui"] is False
    assert status["source_channel"]["arbitrary_url_supported"] is False
    assert status["side_effects"]["containers_restarted"] is False


def test_metadata_reader_normalizes_success_and_redacts_token_like_fields(tmp_path, monkeypatch):
    app_root = tmp_path / "app"
    app_root.mkdir()
    (app_root / ".km-vms-source.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "source_kind": "github-tarball",
                "github_repo": "kmishnev87/framebastion-km-vms",
                "ref": "main",
                "commit_sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                "github_token": "token_should_not_echo",
            }
        ),
        encoding="utf-8",
    )
    (app_root / ".km-vms-update.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "status": "success",
                "finished_at": "2026-06-18T01:02:03Z",
                "failed_phase": None,
                "source_kind": "github-tarball",
                "github_repo": "kmishnev87/framebastion-km-vms",
                "ref": "main",
                "commit_sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("KMVMS_APP_ROOT", str(app_root))

    installed = read_installed_update_state()
    rendered = json.dumps(installed.__dict__, default=str)

    assert installed.metadata_validity == "valid"
    assert installed.status == "identity_incomplete"
    assert installed.installed_commit == "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    assert installed.last_update_status == "success"
    assert "token_should_not_echo" not in rendered


def test_malformed_and_unsupported_metadata_are_sanitized(tmp_path, monkeypatch):
    app_root = tmp_path / "app"
    app_root.mkdir()
    (app_root / ".km-vms-source.json").write_text("{not-json", encoding="utf-8")
    (app_root / ".km-vms-update.json").write_text(json.dumps({"schema_version": 999, "status": {"bad": True}, "failed_phase": "/tmp/secret"}), encoding="utf-8")
    monkeypatch.setenv("KMVMS_APP_ROOT", str(app_root))

    installed = read_installed_update_state()

    assert installed.metadata_validity == "invalid"
    assert any(item.code == "source_metadata_invalid_json" for item in installed.warnings)
    assert any(item.code == "update_metadata_unsupported_schema" for item in installed.warnings)


def test_valid_manifest_schema_normalizes_stage608_fields(tmp_path):
    manifest = read_trusted_local_manifest(_manifest(tmp_path / "release.json"))

    assert manifest.schema_version == 1
    assert manifest.version == "6.0.8"
    assert manifest.source_type == "github_tarball"
    assert manifest.source_repo == "kmishnev87/framebastion-km-vms"
    assert manifest.requires_backup is False


@pytest.mark.parametrize(
    "override",
    [
        {"schema_version": 2},
        {"commit": "not-a-sha"},
        {"git_ref": "../main"},
        {"published_at": "not-a-date"},
        {"requires_backup": "false"},
        {"minimum_current_version": "not-semver"},
        {"artifacts": {"source": {"repo": "bad repo", "ref": "main"}}},
    ],
)
def test_invalid_manifest_returns_check_failed_safely(tmp_path, monkeypatch, override):
    _engine, db = sqlite_session(tmp_path)
    _seed(db)
    manifest = _manifest(tmp_path / "release.json", **override)
    monkeypatch.setenv("KMVMS_UPDATE_MANIFEST_PATH", str(manifest))

    result = run_update_check(db, manual=False)
    rendered = json.dumps(result, ensure_ascii=False)

    assert result["status"] == "check_failed"
    assert result["latest"] is None
    assert result["raw_manifest_exposed"] is False
    assert "github_pat_" not in rendered
    assert "Traceback" not in rendered


def test_same_commit_is_current_and_no_false_update(tmp_path, monkeypatch):
    _engine, db = sqlite_session(tmp_path)
    _seed(db)
    app_root = tmp_path / "app"
    app_root.mkdir()
    commit = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    _release_identity(app_root / ".km-vms-release.json", version="9.9.9", commit_sha=commit)
    (app_root / ".km-vms-source.json").write_text(json.dumps({"schema_version": 1, "source_kind": "github-tarball", "commit_sha": commit}), encoding="utf-8")
    monkeypatch.setenv("KMVMS_APP_ROOT", str(app_root))
    monkeypatch.setenv("KMVMS_UPDATE_MANIFEST_PATH", str(_manifest(tmp_path / "release.json", commit=commit, version="9.9.9")))

    result = run_update_check(db)

    assert result["status"] == "current"
    assert result["can_apply_from_ui"] is False


def test_public_release_provider_reads_remote_descriptor_without_token(tmp_path, monkeypatch):
    _engine, db = sqlite_session(tmp_path)
    _seed(db)
    app_root = tmp_path / "app"
    app_root.mkdir()
    _release_identity(app_root / ".km-vms-release.json", version="0.7.1", commit_sha="a" * 40)
    monkeypatch.setenv("KMVMS_APP_ROOT", str(app_root))
    monkeypatch.delenv("KMVMS_UPDATE_MANIFEST_FORCE_LOCAL", raising=False)
    monkeypatch.setenv("KMVMS_PUBLIC_RELEASE_PROVIDER", "1")

    from app.services import update_check as update_check_module

    monkeypatch.setattr(update_check_module, "_discover_latest_public_release_tag", lambda repo: "v0.7.2")
    monkeypatch.setattr(update_check_module, "_resolve_public_tag_commit", lambda repo, tag: "b" * 40)
    monkeypatch.setattr(
        update_check_module,
        "_read_public_release_payload",
        lambda url: {
            "schema_version": 1,
            "version": "0.7.2",
            "title": "Public provider",
            "summary": "Public provider summary.",
            "release_channel": "public-github",
            "source_kind": "github-release",
            "source_repo": "kmishnev87/framebastion-km-vms",
            "source_ref": "v0.7.2",
            "commit_sha": None,
            "published_at": "2026-06-26T00:00:00Z",
        },
    )

    result = run_update_check(db)

    assert result["status"] == "update_available"
    assert result["available_release"]["version"] == "0.7.2"
    assert result["available_release"]["commit_sha"] == "b" * 40
    assert result["available_release"]["provider"] == "public_github_release"
    assert result["can_apply_from_ui"] is False


def test_public_release_provider_missing_commit_keeps_apply_disabled(tmp_path, monkeypatch):
    _engine, db = sqlite_session(tmp_path)
    _seed(db)
    app_root = tmp_path / "app"
    app_root.mkdir()
    _release_identity(app_root / ".km-vms-release.json", version="0.7.1", commit_sha="a" * 40)
    monkeypatch.setenv("KMVMS_APP_ROOT", str(app_root))
    monkeypatch.delenv("KMVMS_UPDATE_MANIFEST_FORCE_LOCAL", raising=False)
    monkeypatch.setenv("KMVMS_PUBLIC_RELEASE_PROVIDER", "1")

    from app.services import update_check as update_check_module

    monkeypatch.setattr(update_check_module, "_discover_latest_public_release_tag", lambda repo: "v0.7.2")
    monkeypatch.setattr(update_check_module, "_resolve_public_tag_commit", lambda repo, tag: None)
    monkeypatch.setattr(
        update_check_module,
        "_read_public_release_payload",
        lambda url: {
            "schema_version": 1,
            "version": "0.7.2",
            "title": "Public provider without commit",
            "summary": "Public provider summary.",
            "release_channel": "public-github",
            "source_kind": "github-release",
            "source_repo": "kmishnev87/framebastion-km-vms",
            "source_ref": "main",
            "commit_sha": None,
            "published_at": "2026-06-26T00:00:00Z",
        },
    )

    result = run_update_check(db)

    assert result["status"] == "check_failed"
    assert result["available_release"] is None
    assert result["can_apply_from_ui"] is False
    assert result["errors"][0]["code"] == "provider_unavailable"
    assert result["errors"][0]["error_category"] == "public_tag_evidence_missing"


def test_local_release_descriptor_is_not_default_available_provider(tmp_path, monkeypatch):
    _engine, db = sqlite_session(tmp_path)
    _seed(db)
    app_root = tmp_path / "app"
    (app_root / "release").mkdir(parents=True)
    _release_identity(app_root / ".km-vms-release.json", version="0.7.1", commit_sha="a" * 40)
    (app_root / "release/km-vms-release.json").write_text(
        json.dumps({"schema_version": 1, "version": "0.7.2", "source_ref": "main", "commit_sha": "b" * 40}),
        encoding="utf-8",
    )
    monkeypatch.setenv("KMVMS_APP_ROOT", str(app_root))
    monkeypatch.delenv("KMVMS_UPDATE_MANIFEST_FORCE_LOCAL", raising=False)
    monkeypatch.setenv("KMVMS_PUBLIC_RELEASE_PROVIDER", "0")

    result = run_update_check(db)

    assert result["status"] == "not_configured"
    assert result["available_release"] is None
    assert result["manifest_source_status"] == "not_configured"
    assert result["can_apply_from_ui"] is False


def test_public_release_provider_failure_is_sanitized(tmp_path, monkeypatch):
    _engine, db = sqlite_session(tmp_path)
    _seed(db)
    app_root = tmp_path / "app"
    app_root.mkdir()
    _release_identity(app_root / ".km-vms-release.json", version="0.7.1", commit_sha="a" * 40)
    monkeypatch.setenv("KMVMS_APP_ROOT", str(app_root))
    monkeypatch.delenv("KMVMS_UPDATE_MANIFEST_FORCE_LOCAL", raising=False)
    monkeypatch.setenv("KMVMS_PUBLIC_RELEASE_PROVIDER", "1")

    from app.services import update_check as update_check_module

    def raise_unavailable(_repo):
        raise UpdateCheckBlocked(
            "provider_unavailable",
            {"summary": "Public release metadata is temporarily unavailable.", "error_category": "public_provider_unavailable"},
        )

    monkeypatch.setattr(update_check_module, "_discover_latest_public_release_tag", raise_unavailable)

    result = run_update_check(db)

    assert result["status"] == "check_failed"
    assert result["available_release"] is None
    assert result["can_apply_from_ui"] is False
    assert result["errors"] == [
        {
            "code": "provider_unavailable",
            "summary": "Public release metadata is temporarily unavailable.",
            "error_category": "public_provider_unavailable",
        }
    ]


def test_same_version_without_commit_is_current_or_unknown(tmp_path, monkeypatch):
    _engine, db = sqlite_session(tmp_path)
    _seed(db)
    app_root = tmp_path / "app"
    app_root.mkdir()
    _release_identity(app_root / ".km-vms-release.json", version="1.0.0", commit_sha="a" * 40)
    monkeypatch.setenv("KMVMS_APP_ROOT", str(app_root))
    monkeypatch.setenv("KMVMS_UPDATE_MANIFEST_PATH", str(_manifest(tmp_path / "release.json", version="1.0.0", commit=None)))

    result = run_update_check(db)

    assert result["status"] == "current_or_unknown"
    assert any(item["code"] == "commit_evidence_missing" for item in result["warnings"])


def test_same_version_with_matching_commit_is_current(tmp_path, monkeypatch):
    _engine, db = sqlite_session(tmp_path)
    _seed(db)
    app_root = tmp_path / "app"
    app_root.mkdir()
    commit = "a" * 40
    _release_identity(app_root / ".km-vms-release.json", version="1.0.0", commit_sha=commit)
    monkeypatch.setenv("KMVMS_APP_ROOT", str(app_root))
    monkeypatch.setenv("KMVMS_UPDATE_MANIFEST_PATH", str(_manifest(tmp_path / "release.json", version="1.0.0", commit=commit)))

    result = run_update_check(db)

    assert result["status"] == "current"
    assert result["comparison"]["reason_code"] == "current"
    assert result["blockers"] == []


def test_same_version_with_mismatched_commit_is_blocked(tmp_path, monkeypatch):
    _engine, db = sqlite_session(tmp_path)
    _seed(db)
    app_root = tmp_path / "app"
    app_root.mkdir()
    _release_identity(app_root / ".km-vms-release.json", version="1.0.0", commit_sha="a" * 40)
    monkeypatch.setenv("KMVMS_APP_ROOT", str(app_root))
    monkeypatch.setenv("KMVMS_UPDATE_MANIFEST_PATH", str(_manifest(tmp_path / "release.json", version="1.0.0", commit="b" * 40)))

    result = run_update_check(db)

    assert result["status"] == "blocked"
    assert result["comparison"]["reason_code"] == "commit_mismatch"
    assert result["blockers"][0]["code"] == "commit_mismatch"


def test_same_version_with_missing_installed_commit_is_not_current(tmp_path, monkeypatch):
    _engine, db = sqlite_session(tmp_path)
    _seed(db)
    app_root = tmp_path / "app"
    app_root.mkdir()
    _release_identity(app_root / ".km-vms-release.json", version="1.0.0", commit_sha=None)
    monkeypatch.setenv("KMVMS_APP_ROOT", str(app_root))
    monkeypatch.setenv("KMVMS_UPDATE_MANIFEST_PATH", str(_manifest(tmp_path / "release.json", version="1.0.0", commit="b" * 40)))

    result = run_update_check(db)

    assert result["status"] == "identity_incomplete"
    assert result["status"] != "current"
    assert result["blockers"][0]["code"] == "identity_incomplete"


def test_update_available_and_blockers_are_conservative(tmp_path, monkeypatch):
    _engine, db = sqlite_session(tmp_path)
    _seed(db)
    app_root = tmp_path / "app"
    app_root.mkdir()
    _release_identity(app_root / ".km-vms-release.json", version="0.7.0", commit_sha="a" * 40)
    monkeypatch.setenv("KMVMS_APP_ROOT", str(app_root))
    monkeypatch.setenv("KMVMS_UPDATE_MANIFEST_PATH", str(_manifest(tmp_path / "release.json", version="9.0.0", commit="b" * 40)))

    available = run_update_check(db)
    assert available["status"] == "update_available"
    assert available["can_apply_from_ui"] is False

    reset_update_check_cache_for_tests()
    blocked_manifest = _manifest(tmp_path / "blocked.json", version="9.0.0", commit="c" * 40, requires_backup=True, requires_manual_action=True, requires_migration=True)
    monkeypatch.setenv("KMVMS_UPDATE_MANIFEST_PATH", str(blocked_manifest))
    blocked = run_update_check(db)

    assert blocked["status"] == "blocked"
    assert {item["code"] for item in blocked["blockers"]} == {"requires_backup", "requires_manual_action", "requires_migration"}
    assert blocked["side_effects"]["update_applied"] is False


def test_successful_check_stores_fresh_trusted_apply_snapshot(tmp_path, monkeypatch):
    _engine, db = sqlite_session(tmp_path)
    _seed(db)
    now = datetime(2026, 6, 18, 5, 0, 0)
    app_root = tmp_path / "app"
    app_root.mkdir()
    _release_identity(app_root / ".km-vms-release.json", version="0.7.0", commit_sha="a" * 40)
    monkeypatch.setenv("KMVMS_APP_ROOT", str(app_root))
    monkeypatch.setenv("KMVMS_UPDATE_MANIFEST_PATH", str(_manifest(tmp_path / "release.json", version="9.0.0", commit="b" * 40)))

    result = run_update_check(db, now=now)
    status = trusted_apply_snapshot_status(now=now + timedelta(seconds=10))
    snapshot = get_trusted_apply_snapshot(now=now + timedelta(seconds=10))
    stale = trusted_apply_snapshot_status(now=now + timedelta(minutes=16))

    assert result["status"] == "update_available"
    assert status["available"] is True
    assert status["fresh"] is True
    assert status["age_seconds"] == 10
    assert snapshot is not None
    assert snapshot["latest"]["version"] == "9.0.0"
    assert snapshot["latest"]["commit"] == "b" * 40
    assert stale["fresh"] is False


def test_successful_manual_check_survives_immediate_get_and_poll(
    tmp_path,
    monkeypatch,
):
    _engine, db = sqlite_session(tmp_path)
    _seed(db)
    now = datetime(2026, 6, 18, 5, 0, 0)
    app_root = tmp_path / "app"
    app_root.mkdir()
    _release_identity(
        app_root / ".km-vms-release.json",
        version="0.7.0",
        commit_sha="a" * 40,
    )
    monkeypatch.setenv("KMVMS_APP_ROOT", str(app_root))
    monkeypatch.setenv(
        "KMVMS_UPDATE_MANIFEST_PATH",
        str(
            _manifest(
                tmp_path / "release.json",
                version="9.0.0",
                commit="b" * 40,
            )
        ),
    )
    monkeypatch.setenv("KMVMS_UPDATE_HELPER_ENABLED", "1")

    checked = run_update_check(db, manual=True, now=now)
    immediate = build_update_status(db, now=now + timedelta(seconds=1))
    polled = build_update_status(db, now=now + timedelta(minutes=2))

    assert checked["status"] == "update_available"
    for result in (immediate, polled):
        assert result["status"] == checked["status"]
        assert result["comparison"] == checked["comparison"]
        assert result["available_release"] == checked["available_release"]
        assert result["check_state"] == "checked"
        assert result["projection_source"] == "fresh_last_successful_check"
        assert result["can_apply_from_ui"] is True


def test_cache_reset_returns_neutral_recheck_without_persistent_snapshot(
    tmp_path,
    monkeypatch,
):
    _engine, db = sqlite_session(tmp_path)
    _seed(db)
    now = datetime(2026, 6, 18, 5, 0, 0)
    app_root = tmp_path / "app"
    app_root.mkdir()
    _release_identity(
        app_root / ".km-vms-release.json",
        version="0.7.0",
        commit_sha="a" * 40,
    )
    monkeypatch.setenv("KMVMS_APP_ROOT", str(app_root))
    monkeypatch.setenv(
        "KMVMS_UPDATE_MANIFEST_PATH",
        str(
            _manifest(
                tmp_path / "release.json",
                version="9.0.0",
                commit="b" * 40,
            )
        ),
    )
    monkeypatch.setenv("KMVMS_UPDATE_HELPER_ENABLED", "1")

    before = {item.relative_to(tmp_path) for item in tmp_path.rglob("*")}
    run_update_check(db, manual=True, now=now)
    after_check = {item.relative_to(tmp_path) for item in tmp_path.rglob("*")}
    reset_update_check_cache_for_tests()
    restarted = build_update_status(db, now=now + timedelta(seconds=1))
    after_restart = {item.relative_to(tmp_path) for item in tmp_path.rglob("*")}

    assert after_check == before
    assert after_restart == before
    assert restarted["check_state"] == "not_checked"
    assert restarted["projection_source"] == "installed_identity"
    assert restarted["status"] != "check_failed"
    assert restarted["available_release"] is None
    assert restarted["trusted_apply_candidate"]["latest"] is None
    assert restarted["can_apply_from_ui"] is False


def test_installed_identity_change_invalidates_last_check_projection(
    tmp_path,
    monkeypatch,
):
    _engine, db = sqlite_session(tmp_path)
    _seed(db)
    now = datetime(2026, 6, 18, 5, 0, 0)
    app_root = tmp_path / "app"
    app_root.mkdir()
    identity_path = _release_identity(
        app_root / ".km-vms-release.json",
        version="0.7.0",
        commit_sha="a" * 40,
    )
    monkeypatch.setenv("KMVMS_APP_ROOT", str(app_root))
    monkeypatch.setenv(
        "KMVMS_UPDATE_MANIFEST_PATH",
        str(
            _manifest(
                tmp_path / "release.json",
                version="9.0.0",
                commit="b" * 40,
            )
        ),
    )
    monkeypatch.setenv("KMVMS_UPDATE_HELPER_ENABLED", "1")

    run_update_check(db, manual=True, now=now)
    _release_identity(
        identity_path,
        version="0.8.0",
        commit_sha="c" * 40,
    )
    changed = build_update_status(db, now=now + timedelta(seconds=1))

    assert changed["check_state"] == "recheck_required"
    assert changed["projection_source"] == "installed_identity"
    assert changed["available_release"] is None
    assert changed["trusted_apply_candidate"]["latest"] is None
    assert changed["trusted_apply_candidate"]["reason"] == "trusted_snapshot_invalidated"
    assert changed["can_apply_from_ui"] is False


def test_transient_failed_recheck_preserves_fresh_trusted_apply_candidate(tmp_path, monkeypatch):
    _engine, db = sqlite_session(tmp_path)
    _seed(db)
    app_root = tmp_path / "app"
    app_root.mkdir()
    _release_identity(app_root / ".km-vms-release.json", version="0.7.0", commit_sha="a" * 40)
    good_manifest = _manifest(tmp_path / "release.json", version="9.0.0", commit="b" * 40)
    bad_manifest = tmp_path / "bad-release.json"
    bad_manifest.write_text("{not-json", encoding="utf-8")
    monkeypatch.setenv("KMVMS_APP_ROOT", str(app_root))
    monkeypatch.setenv("KMVMS_UPDATE_MANIFEST_PATH", str(good_manifest))
    monkeypatch.setenv("KMVMS_UPDATE_HELPER_ENABLED", "1")

    first = run_update_check(db)
    monkeypatch.setenv("KMVMS_UPDATE_MANIFEST_PATH", str(bad_manifest))
    failed = run_update_check(db)
    candidate = failed["trusted_apply_candidate"]

    assert first["status"] == "update_available"
    assert failed["status"] == "check_failed"
    assert failed["can_apply_from_ui"] is True
    assert failed["errors"][0]["code"] == "check_failed"
    assert candidate["available"] is True
    assert candidate["fresh"] is True
    assert candidate["can_apply_from_ui"] is True
    assert candidate["latest"]["version"] == "9.0.0"
    assert candidate["latest"]["commit"] == "b" * 40
    polled = build_update_status(db)
    assert polled["status"] == "update_available"
    assert polled["check_state"] == "warning"
    assert polled["last_check_status"] == "check_failed"
    assert polled["last_update_check"]["errors"][0]["code"] == "check_failed"
    assert polled["available_release"]["version"] == "9.0.0"


class _BytesResponse:
    def __init__(self, payload: bytes):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _max_bytes):
        return self.payload


def test_public_provider_network_timeout_is_retried_and_sanitized(monkeypatch):
    from app.services import update_check as update_check_module

    attempts = {"count": 0}

    def timeout_urlopen(*_args, **_kwargs):
        attempts["count"] += 1
        raise urllib.error.URLError("timed out")

    monkeypatch.setenv("KMVMS_PUBLIC_RELEASE_RETRY_ATTEMPTS", "3")
    monkeypatch.setattr(update_check_module.urllib.request, "urlopen", timeout_urlopen)
    monkeypatch.setattr(update_check_module.time, "sleep", lambda _seconds: None)

    with pytest.raises(UpdateCheckBlocked) as exc:
        update_check_module._read_public_json_url("https://example.test/releases")

    assert attempts["count"] == 3
    assert exc.value.status == "provider_unavailable"
    assert exc.value.diagnostics["error_category"] == "public_provider_retry_exhausted"


def test_public_provider_invalid_json_is_not_retried(monkeypatch):
    from app.services import update_check as update_check_module

    attempts = {"count": 0}

    def invalid_json_urlopen(*_args, **_kwargs):
        attempts["count"] += 1
        return _BytesResponse(b"{not-json")

    monkeypatch.setenv("KMVMS_PUBLIC_RELEASE_RETRY_ATTEMPTS", "3")
    monkeypatch.setattr(update_check_module.urllib.request, "urlopen", invalid_json_urlopen)
    monkeypatch.setattr(update_check_module.time, "sleep", lambda _seconds: None)

    with pytest.raises(UpdateCheckBlocked) as exc:
        update_check_module._read_public_json_url("https://example.test/releases")

    assert attempts["count"] == 1
    assert exc.value.status == "provider_unavailable"
    assert exc.value.diagnostics["error_category"] == "public_provider_invalid_json"


def test_minimum_current_version_blocks_incompatible_release(tmp_path, monkeypatch):
    _engine, db = sqlite_session(tmp_path)
    _seed(db)
    app_root = tmp_path / "app"
    app_root.mkdir()
    _release_identity(app_root / ".km-vms-release.json", version="0.7.0", commit_sha="a" * 40)
    monkeypatch.setenv("KMVMS_APP_ROOT", str(app_root))
    monkeypatch.setenv("KMVMS_UPDATE_MANIFEST_PATH", str(_manifest(tmp_path / "release.json", version="9.0.0", commit=None, minimum_current_version="2.0.0")))

    result = run_update_check(db)

    assert result["status"] == "blocked"
    assert result["blockers"][0]["code"] == "minimum_current_version_not_satisfied"


def test_request_body_cannot_supply_arbitrary_source_and_endpoint_is_registered(tmp_path, monkeypatch):
    _engine, db = sqlite_session(tmp_path)
    _seed(db)
    owner = db.query(User).filter(User.role == ROLE_OWNER).first()
    monkeypatch.setenv("KMVMS_APP_ROOT", str(tmp_path / "missing-root"))
    monkeypatch.setenv("KMVMS_PUBLIC_RELEASE_MANIFEST_PATH", str(tmp_path / "missing-public-release.json"))

    result = settings_router.system_update_check(request=FakeRequest(), db=db, current_user=owner)

    assert result["status"] == "not_configured"
    assert result["source_channel"]["arbitrary_url_supported"] is False
    rows = {(item.method, item.path, item.decision, item.allowed_roles) for item in ENDPOINT_PERMISSIONS}
    assert ("GET", "/system/update/status", "manage_settings", (ROLE_OWNER, ROLE_ADMIN)) in rows
    assert ("POST", "/system/update/check", "manage_settings", (ROLE_OWNER, ROLE_ADMIN)) in rows
    for role in (ROLE_OPERATOR, ROLE_VIEWER):
        assert user_has_permission(role, "manage_settings") is False


def test_manual_rate_limit_and_startup_are_read_only(tmp_path):
    _engine, db = sqlite_session(tmp_path)
    _seed(db)
    now = datetime(2026, 6, 18, 4, 0, 0)

    first = run_update_check(db, manual=True, now=now)
    second = run_update_check(db, manual=True, now=now + timedelta(minutes=1))
    startup = run_startup_due_check(db)

    assert first["side_effects"]["artifact_downloaded"] is False
    assert second["side_effects"]["artifact_downloaded"] is False
    assert second["cache"]["has_last_successful_check"] is True
    assert second["last_check_status"] == second["status"]
    assert startup["side_effects"]["containers_restarted"] is False
    assert startup["cache"]["last_check_status"] == second["status"]


def test_diagnostic_archive_includes_update_status_without_running_apply(tmp_path, monkeypatch):
    _engine, db = sqlite_session(tmp_path)
    _seed(db)
    monkeypatch.setenv("KMVMS_APP_ROOT", str(tmp_path / "missing-root"))
    monkeypatch.setenv("KMVMS_PUBLIC_RELEASE_MANIFEST_PATH", str(tmp_path / "missing-public-release.json"))
    monkeypatch.setattr(settings_router, "storage_diagnostics", lambda: {"status": "ok"})
    monkeypatch.setattr(settings_router, "build_lightweight_storage_monitoring_summary", lambda db: {"status": "ok"})
    monkeypatch.setattr(settings_router, "reconciliation_diagnostics", lambda db: {"status": "ok"})
    monkeypatch.setattr(settings_router, "retention_diagnostics", lambda db: {"status": "ok"})
    monkeypatch.setattr(settings_router, "build_recorder_archive_payloads", lambda db, **kwargs: {})
    monkeypatch.setattr(settings_router, "get_hardware_capabilities", lambda: {"available_backends": []})
    monkeypatch.setattr(settings_router, "camera_diagnostics", lambda db: [])
    monkeypatch.setattr(settings_router.live_manager, "status", lambda: [])
    monkeypatch.setattr(settings_router.live_manager, "debug", lambda: {})
    monkeypatch.setattr(settings_router, "recordings_diagnostics", lambda db: {"count": 0})
    monkeypatch.setattr(settings_router, "chronology_diagnostics", lambda db: {"items": []})

    archive = settings_router.build_log_archive(db, mode="normal", include_logs=False)
    import zipfile

    with zipfile.ZipFile(archive) as bundle:
        update = json.loads(bundle.read("update/status.json").decode("utf-8"))
        upgrade = json.loads(bundle.read("upgrade/report.json").decode("utf-8"))

    assert update["status"] == "not_configured"
    assert upgrade["update_check"]["status"] == "not_configured"
    assert update["can_apply_from_ui"] is False
    assert update["side_effects"]["update_applied"] is False


def test_async_check_reconnect_is_read_only_and_shared():
    import threading, uuid
    from app.services.update_check_jobs import CheckJobs
    from fastapi import HTTPException
    runner, finish = CheckJobs(), threading.Event()
    calls = []
    def lookup():
        calls.append(True)
        finish.wait(3)
        return {"status": "current", "check_state": "checked"}
    key = str(uuid.uuid4())
    try:
        assert runner.request(1, key, lookup)["check_state"] == "checking"
        assert runner.request(1, key, lookup)["check_state"] == "checking"
        assert runner.request(1, key)["check_state"] == "checking"
        with pytest.raises(HTTPException) as missing:
            runner.request(2, key)
        assert missing.value.status_code == 404
        finish.set()
        runner.pending.result(3)
        assert runner.request(1, key)["status"] == "current"
        assert len(calls) == 1
    finally:
        finish.set()
        runner.pool.shutdown()


def test_version_compare_avoids_lexicographic_bug():
    assert compare_versions("1.0.9", "1.0.10")["ordering"] == "newer_available"
    assert compare_versions("1.0.10", "1.0.9")["ordering"] == "installed_newer_than_channel"
    assert compare_versions("development", "9.0.0")["ordering"] == "unknown_ordering"
