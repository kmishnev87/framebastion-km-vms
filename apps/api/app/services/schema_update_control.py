from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import stat
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from app.core.user_sessions import account_session_generation, user_session_generation
from app.models.schema_migration_control import (
    SchemaMigrationAttempt,
    SchemaMigrationControl,
)
from app.models.schema_version import (
    SchemaMigrationHistory,
    SchemaVersionState,
)
from app.services.schema_migrations import (
    MIGRATION_SOURCE,
    PRODUCTION_MIGRATIONS,
    STAGE660128_REMEDIATION_COMPATIBILITY_PREPARATION,
    migration_definition_fingerprint,
    migration_registry_fingerprint,
    preparation_definition_fingerprint,
    validate_current_target_schema,
)
from app.services.schema_versioning import (
    CURRENT_BASELINE_ID,
    CURRENT_MIGRATION_ID,
    CURRENT_STATE_ID,
    SAFE_STATUSES,
)


from app.services.schema_update_types import (
    SchemaControlError,
    stable_failure_reason,
    UpdateContext,
    ExecutionStatusObservation,
    RetryClassification,
    canonical_bytes,
)
from app.services.schema_update_shapes import (
    _normalize_sql,
    _constraint_payload,
    database_shape_payload,
    database_shape_fingerprint,
    current_schema_version,
    database_is_empty,
    canonical_schema_history_fingerprint,
)
from app.services.schema_update_history import SchemaHistoryValidator
from app.services.schema_update_compatibility import SchemaTransitionCompatibility
from app.services.schema_update_attempts import SchemaAttemptStore
from app.services.schema_update_receipts import SchemaStageReceipts
from app.services.schema_update_execution import SchemaExecutionStatus, _raise_status_observation_error, wait_for_writer_quiescence

CONTROL_ROOT = Path(os.getenv("UPDATE_CONTROL_ROOT") or "/update-control")
REQUEST_PATH = CONTROL_ROOT / "schema-update-request.json"
PRE_OVERLAY_IDENTITY_PATH = CONTROL_ROOT / "pre-overlay-source-identity.json"
UPDATE_STATUS_PATH = CONTROL_ROOT / "update-status.json"
CONTROL_BOOTSTRAP_RECEIPT_PATH = (
    CONTROL_ROOT / "schema-control-bootstrap.signed.json"
)
AUTH_PATH = CONTROL_ROOT / "schema-auth-snapshot.signed.json"
PREPARATION_RECEIPT_PATH = CONTROL_ROOT / "schema-preparation-receipt.signed.json"
RECOVERY_RECEIPT_PATH = CONTROL_ROOT / "operation-recovery-receipt.signed.json"
GATE_RECEIPT_PATH = CONTROL_ROOT / "schema-gate-receipt.signed.json"
RETRY_ADMISSION_PATH = CONTROL_ROOT / "update-retry-admission.signed.json"
SCHEMA_MUTATION_STATE_PATH = CONTROL_ROOT / "schema-mutation-state.json"
RELEASE_PATH = Path(
    os.getenv("KMVMS_RELEASE_IDENTITY_FILE") or "/app/.km-vms-release.json"
)
JWT_SECRET = str(os.getenv("JWT_SECRET") or "")
MAX_CONTROL_BYTES = 64 * 1024
MAX_DETAILS_BYTES = 8 * 1024
MAX_TIMESTAMP_LENGTH = 80
TARGET_SCHEMA_VERSION = 20
REQUEST_RE = re.compile(r"^(?:update|stage609)-[0-9a-f]{32}$")
ATTEMPT_RE = re.compile(r"^migration-attempt-[0-9a-f]{32}$")
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$", re.IGNORECASE)
SAFE_SUBJECT_RE = re.compile(r"^[A-Za-z0-9_.@-]{1,100}$")
ALLOWED_ROLES = {"owner", "admin"}
CONTROL_BOOTSTRAP_MIGRATION_ID = "stage660128_migration_control_bootstrap_v1"
EXACT_TARGET_STATE_SOURCES = {"fresh_create_all", MIGRATION_SOURCE}
ACTIVE_UPDATE_STATUSES = frozenset(
    {
        "queued",
        "starting_helper",
        "preflight",
        "acquire_source",
        "downloading",
        "extracting",
        "validating_source",
        "overlay",
        "applying",
        "compose_config",
        "rebuilding",
        "restarting",
        "health_check",
        "commit_verification",
        "preparing",
        "staging",
        "activating",
        "reconnecting",
        "rolling_back",
    }
)
TERMINAL_UPDATE_STATUSES = frozenset(
    {"completed", "failed", "failed_rolled_back", "cancelled", "blocked"}
)
# Recognizing a lifecycle status is not permission to run DDL at that stage.
SCHEMA_MUTATION_UPDATE_STATUSES = ACTIVE_UPDATE_STATUSES - {
    "activating", "reconnecting", "rolling_back",
}
SCHEMA_COMPLETED_ACTIVATION_STATUSES = frozenset({
    "preparing", "applying", "restarting", "health_check",
    "commit_verification", "activating", "reconnecting",
})
INACTIVE_UPDATE_STATUSES = frozenset({"idle", "unknown"})
KNOWN_UPDATE_STATUSES = (
    ACTIVE_UPDATE_STATUSES
    | TERMINAL_UPDATE_STATUSES
    | INACTIVE_UPDATE_STATUSES
)
UNBOUND_STATUS_SENTINEL_STATUSES = frozenset(
    {"idle", "unknown", "blocked"}
)
UNBOUND_STATUS_SENTINEL_KEY_SETS = (
    frozenset({"schema_version", "status"}),
    frozenset({"schema_version", "status", "request_id"}),
)
SIGNED_AUTHORITY_PATH_NAMES = {
    "auth_snapshot": "schema-auth-snapshot.signed.json",
    "control_bootstrap_receipt": "schema-control-bootstrap.signed.json",
    "preparation_receipt": "schema-preparation-receipt.signed.json",
    "recovery_receipt": "operation-recovery-receipt.signed.json",
    "gate_receipt": "schema-gate-receipt.signed.json",
    "retry_admission": "update-retry-admission.signed.json",
}
SAFE_RETRY_REASONS = frozenset(
    {
        "test_injected_preparation_failure_before_ddl",
        "test_injected_preparation_failure_after_ddl",
        "test_injected_retryable_schema_failure",
    }
)
REQUEST_SOURCE_FIELDS = {
    "kind",
    "channel",
    "version",
    "commit",
    "apply_ref",
    "ref",
    "repo",
    "source_type",
}
LEGACY_MINIMAL_REQUEST_FIELDS = {
    "schema_version",
    "request_id",
    "requested_at",
    "intent",
    "confirmed",
    "source",
}
LEGACY_HISTORICAL_REQUEST_FIELDS = LEGACY_MINIMAL_REQUEST_FIELDS | {
    "requested_by",
    "preflight_required",
    "status_path",
}
LEGACY_SNAPSHOT_REQUEST_FIELDS = LEGACY_HISTORICAL_REQUEST_FIELDS | {
    "apply_candidate",
}
LEGACY_TRANSITIONAL_REQUEST_FIELDS = LEGACY_SNAPSHOT_REQUEST_FIELDS | {
    "submission_id",
}
SCHEMA_RETRY_REQUEST_FIELDS = LEGACY_HISTORICAL_REQUEST_FIELDS | {
    "retry_of_request_id",
    "migration_attempt_id",
}
LEGACY_STATUS_VERSION_FROM_REQUEST_PROFILES = frozenset(
    {"minimal", "historical", "snapshot"}
)
CURRENT_REQUEST_FIELDS = {
    "schema_version",
    "request_id",
    "submission_id",
    "requested_at",
    "requested_by",
    "intent",
    "source",
    "apply_candidate",
    "confirmed",
    "preflight_required",
    "status_path",
}
RELEASE_IDENTITY_REQUIRED_FIELDS = {
    "schema_version",
    "product",
    "version",
    "release_channel",
    "source_kind",
    "source_repo",
    "source_ref",
    "commit_sha",
    "installed_at",
    "installed_by",
    "metadata_status",
    "metadata_source",
}
RELEASE_IDENTITY_OPTIONAL_NOTE_FIELDS = {
    "title",
    "summary",
    "changelog",
    "title_i18n",
    "summary_i18n",
    "changelog_i18n",
}
RELEASE_NOTE_LOCALES = frozenset({"en", "ru", "zh-CN"})
RELEASE_NOTE_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
RELEASE_NOTE_SENSITIVE_RE = re.compile(
    r"(github_pat_|ghp_|Bearer\s+|rtsp://[^@\s]+@|"
    r"postgresql://[^:\s]+:[^@\s]+@|"
    r"-----BEGIN [^-]*PRIVATE KEY-----)",
    re.IGNORECASE,
)


UPDATE_LINEAGE_FILENAME = "km-vms-update-lineage.json"
UPDATE_LINEAGE_MAX_BYTES = 128 * 1024


def _update_lineage_path() -> Path:
    configured = str(os.getenv("KMVMS_UPDATE_LINEAGE_FILE") or "").strip()
    if configured:
        return Path(configured)
    candidates = [
        parent / "release" / UPDATE_LINEAGE_FILENAME
        for parent in (Path.cwd(), *Path(__file__).resolve().parents)
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise RuntimeError("update_lineage_file_missing")


def _load_update_lineage() -> dict[str, Any]:
    path = _update_lineage_path()
    info = path.lstat()
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISREG(info.st_mode)
        or info.st_size <= 1
        or info.st_size > UPDATE_LINEAGE_MAX_BYTES
    ):
        raise RuntimeError("update_lineage_file_invalid")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise RuntimeError("update_lineage_json_invalid") from exc
    expected_keys = {
        "schema_version",
        "product",
        "tag_commits",
        "schema_versions",
        "shape_fingerprints",
        "shape_alternates",
    }
    if (
        type(payload) is not dict
        or set(payload) != expected_keys
        or type(payload.get("schema_version")) is not int
        or payload["schema_version"] != 1
        or payload.get("product") != "KM VMS"
    ):
        raise RuntimeError("update_lineage_contract_invalid")
    tag_commits = payload.get("tag_commits")
    schema_versions = payload.get("schema_versions")
    shape_fingerprints = payload.get("shape_fingerprints")
    shape_alternates = payload.get("shape_alternates")
    if not all(
        type(value) is dict
        for value in (
            tag_commits,
            schema_versions,
            shape_fingerprints,
            shape_alternates,
        )
    ):
        raise RuntimeError("update_lineage_maps_invalid")
    versions = list(tag_commits)
    if (
        not versions
        or len(versions) > 256
        or set(versions) != set(schema_versions)
        or set(versions) != set(shape_fingerprints)
        or not set(shape_alternates).issubset(versions)
    ):
        raise RuntimeError("update_lineage_versions_invalid")

    def version_key(value: str) -> tuple[int, int, int]:
        if not re.fullmatch(r"\d+\.\d+\.\d+", value):
            raise RuntimeError("update_lineage_version_invalid")
        return tuple(int(part) for part in value.split("."))

    if versions != sorted(versions, key=version_key):
        raise RuntimeError("update_lineage_order_invalid")
    for version in versions:
        commit = tag_commits.get(version)
        schema_version = schema_versions.get(version)
        shape = shape_fingerprints.get(version)
        alternates = shape_alternates.get(version, [])
        if (
            type(commit) is not str
            or not re.fullmatch(r"[0-9a-f]{40}", commit)
            or type(schema_version) is not int
            or schema_version < 1
            or schema_version > TARGET_SCHEMA_VERSION
            or type(shape) is not str
            or not re.fullmatch(r"[0-9a-f]{64}", shape)
            or type(alternates) is not list
            or len(alternates) > 4
            or len(set(alternates)) != len(alternates)
            or shape in alternates
            or any(
                type(item) is not str
                or not re.fullmatch(r"[0-9a-f]{64}", item)
                for item in alternates
            )
        ):
            raise RuntimeError("update_lineage_entry_invalid")
    return payload


_UPDATE_LINEAGE = _load_update_lineage()
SOURCE_TAG_COMMITS: dict[str, str] = dict(_UPDATE_LINEAGE["tag_commits"])
SOURCE_SCHEMA_VERSIONS: dict[str, int] = dict(
    _UPDATE_LINEAGE["schema_versions"]
)
SOURCE_SHAPE_FINGERPRINTS: dict[str, str] = dict(
    _UPDATE_LINEAGE["shape_fingerprints"]
)
SOURCE_SHAPE_FINGERPRINT_ALTERNATES: dict[str, frozenset[str]] = {
    version: frozenset(values)
    for version, values in _UPDATE_LINEAGE["shape_alternates"].items()
}
TARGET_SHAPE_FINGERPRINT = (
    "730eb6ee347255a5ea004e4603dea927fabe176c4b5458ab87c407895405e324"
)
# Exact v20 shapes: guarded (fresh/upgraded from <=18) or v19-compatible,
# with or without the harmless retired system_name column. No other shapes
# are admissible, even if they have the same schema metadata version.
TARGET_SHAPE_FINGERPRINT_ALTERNATES = frozenset(
    {
        "fe0b5378f20e2dd252766ab110e0bf93e8ccacc9514568a23bc8d4cb7bfa811b",
        "e3e182858e69406333cf7fad99fa14553c4723d3074811e0f78b40a809678e8b",
        "dbf720cbbd031c417cbd834748a6404c621f27499ff680ec884e3604512f2804",
    }
)
TARGET_SHAPE_FINGERPRINTS = frozenset(
    {TARGET_SHAPE_FINGERPRINT, *TARGET_SHAPE_FINGERPRINT_ALTERNATES}
)


CONTROL_DDL = """
CREATE TABLE schema_migration_control (
    id VARCHAR(32) PRIMARY KEY,
    fencing_generation BIGINT NOT NULL,
    owner_attempt_id VARCHAR(64) NOT NULL,
    request_id VARCHAR(80) NOT NULL,
    installed_version VARCHAR(80) NOT NULL,
    installed_commit VARCHAR(40) NOT NULL,
    source_schema_version INTEGER NOT NULL,
    target_commit VARCHAR(40) NOT NULL,
    target_release VARCHAR(80) NOT NULL,
    target_schema_version INTEGER NOT NULL,
    registry_fingerprint VARCHAR(64) NOT NULL,
    plan_fingerprint VARCHAR(64) NOT NULL,
    source_shape_fingerprint VARCHAR(64) NOT NULL,
    control_definition_fingerprint VARCHAR(64) NOT NULL,
    state VARCHAR(20) NOT NULL,
    lease_expires_at TIMESTAMP NOT NULL,
    updated_at TIMESTAMP NOT NULL,
    CONSTRAINT ck_schema_migration_control_fingerprints
        CHECK (
            char_length(registry_fingerprint)=64
            AND char_length(plan_fingerprint)=64
            AND char_length(source_shape_fingerprint)=64
            AND char_length(control_definition_fingerprint)=64
        ),
    CONSTRAINT ck_schema_migration_control_state
        CHECK (state IN ('prepared','recovering','migrating','completed','failed'))
);
CREATE TABLE schema_migration_attempts (
    attempt_id VARCHAR(64) PRIMARY KEY,
    admission_attempt_id VARCHAR(64) NOT NULL,
    request_id VARCHAR(80) NOT NULL,
    migration_id VARCHAR(100) NOT NULL,
    previous_version INTEGER NULL,
    target_version INTEGER NOT NULL,
    status VARCHAR(20) NOT NULL,
    started_at TIMESTAMP NOT NULL,
    completed_at TIMESTAMP NULL,
    fencing_generation BIGINT NOT NULL,
    installed_version VARCHAR(80) NULL,
    installed_commit VARCHAR(40) NULL,
    target_release VARCHAR(80) NOT NULL,
    target_commit VARCHAR(40) NOT NULL,
    registry_fingerprint VARCHAR(64) NOT NULL,
    plan_fingerprint VARCHAR(64) NOT NULL,
    definition_fingerprint VARCHAR(64) NOT NULL,
    before_shape_fingerprint VARCHAR(64) NOT NULL,
    after_shape_fingerprint VARCHAR(64) NULL,
    failure_class VARCHAR(96) NULL,
    failure_summary VARCHAR(300) NULL,
    resumable BOOLEAN NOT NULL DEFAULT FALSE,
    details JSON NOT NULL DEFAULT '{}'::json,
    CONSTRAINT ck_schema_migration_attempt_status
        CHECK (status IN ('started','applied','failed','blocked','interrupted')),
    CONSTRAINT ck_schema_migration_attempt_fingerprints
        CHECK (
            char_length(registry_fingerprint)=64
            AND char_length(plan_fingerprint)=64
            AND char_length(definition_fingerprint)=64
            AND char_length(before_shape_fingerprint)=64
            AND (
                after_shape_fingerprint IS NULL
                OR char_length(after_shape_fingerprint)=64
            )
        )
);
CREATE INDEX ix_schema_migration_attempt_request
    ON schema_migration_attempts (request_id, started_at);
CREATE INDEX ix_schema_migration_attempt_status
    ON schema_migration_attempts (status, started_at);
CREATE UNIQUE INDEX uq_schema_migration_attempt_applied_lineage
    ON schema_migration_attempts (migration_id, definition_fingerprint)
    WHERE status='applied';
"""

CONTROL_DEFINITION_FINGERPRINT = hashlib.sha256(
    re.sub(r"\s+", " ", CONTROL_DDL).strip().encode("utf-8")
).hexdigest()
REGISTRY_FINGERPRINT = migration_registry_fingerprint()












def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def naive_utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)




def bounded_details(payload: dict[str, Any]) -> str:
    rendered = canonical_bytes(payload)
    if len(rendered) > MAX_DETAILS_BYTES:
        raise SchemaControlError("migration_attempt_details_too_large")
    return rendered.decode("utf-8")


def load_json_bytes(raw: bytes) -> dict[str, Any]:
    if len(raw) <= 1 or len(raw) > MAX_CONTROL_BYTES:
        raise SchemaControlError("json_size_invalid")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise SchemaControlError("json_invalid") from exc
    if type(payload) is not dict:
        raise SchemaControlError("json_object_required")
    return payload


def parse_utc(value: Any) -> float:
    if type(value) is not str:
        raise SchemaControlError("timestamp_type_invalid")
    if (
        not value
        or len(value) > MAX_TIMESTAMP_LENGTH
        or "T" not in value
        or not (
            value.endswith("Z")
            or value.endswith("+00:00")
        )
    ):
        raise SchemaControlError("timestamp_format_invalid")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SchemaControlError("timestamp_invalid") from exc
    if (
        parsed.tzinfo is None
        or parsed.utcoffset() != timedelta(0)
    ):
        raise SchemaControlError("timestamp_timezone_invalid")
    return parsed.timestamp()


def exact_string(
    value: Any,
    *,
    code: str,
    max_length: int,
    allow_empty: bool = False,
) -> str:
    if (
        type(value) is not str
        or len(value) > max_length
        or (not allow_empty and not value)
    ):
        raise SchemaControlError(code)
    return value


def _validate_release_note_text(
    value: Any,
    *,
    max_length: int,
    allow_empty: bool = False,
) -> str:
    text = exact_string(
        value,
        code="release_identity_contract_invalid",
        max_length=max_length,
        allow_empty=allow_empty,
    )
    normalized = text.strip()
    if (
        (not normalized and not allow_empty)
        or RELEASE_NOTE_CONTROL_RE.search(normalized)
        or RELEASE_NOTE_SENSITIVE_RE.search(normalized)
    ):
        raise SchemaControlError("release_identity_contract_invalid")
    return normalized


def _validate_release_changelog(value: Any) -> None:
    if type(value) is not list or len(value) > 20:
        raise SchemaControlError("release_identity_contract_invalid")
    for item in value:
        _validate_release_note_text(item, max_length=180)


def _validate_release_identity_notes(release: dict[str, Any]) -> None:
    for key, max_length in (("title", 160), ("summary", 800)):
        if key in release:
            _validate_release_note_text(
                release[key],
                max_length=max_length,
                allow_empty=True,
            )
    if "changelog" in release:
        _validate_release_changelog(release["changelog"])
    for key, max_length in (
        ("title_i18n", 160),
        ("summary_i18n", 800),
    ):
        if key not in release:
            continue
        value = release[key]
        if type(value) is not dict or set(value) != RELEASE_NOTE_LOCALES:
            raise SchemaControlError("release_identity_contract_invalid")
        for locale in ("en", "ru", "zh-CN"):
            _validate_release_note_text(
                value[locale],
                max_length=max_length,
            )
    if "changelog_i18n" in release:
        value = release["changelog_i18n"]
        if type(value) is not dict or set(value) != RELEASE_NOTE_LOCALES:
            raise SchemaControlError("release_identity_contract_invalid")
        for locale in ("en", "ru", "zh-CN"):
            _validate_release_changelog(value[locale])


def _validate_request_source(
    value: Any,
    *,
    minimal_legacy: bool,
) -> dict[str, Any]:
    expected = {"version", "commit"} if minimal_legacy else REQUEST_SOURCE_FIELDS
    if type(value) is not dict or set(value) != expected:
        raise SchemaControlError("request_source_fields_invalid")
    version = exact_string(
        value.get("version"),
        code="request_source_version_invalid",
        max_length=80,
    )
    commit = exact_string(
        value.get("commit"),
        code="request_target_commit_invalid",
        max_length=40,
    )
    if (
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,79}", version)
        or not re.fullmatch(r"[0-9a-fA-F]{40}", commit)
    ):
        raise SchemaControlError("request_source_identity_invalid")
    if minimal_legacy:
        return value
    for key, max_length in (
        ("kind", 40),
        ("channel", 80),
        ("apply_ref", 40),
        ("ref", 120),
        ("repo", 160),
        ("source_type", 40),
    ):
        exact_string(
            value.get(key),
            code="request_source_identity_invalid",
            max_length=max_length,
        )
    if (
        value["kind"] != "trusted_manifest"
        or value["source_type"] != "github_tarball"
        or value["repo"].lower() != "kmishnev87/framebastion-km-vms"
        or not COMMIT_RE.fullmatch(value["apply_ref"])
        or value["apply_ref"].lower() != commit.lower()
        or ".." in value["ref"]
        or "@{" in value["ref"]
        or value["ref"].endswith(".")
    ):
        raise SchemaControlError("request_source_identity_invalid")
    return value


def _validate_apply_candidate(value: Any) -> None:
    if type(value) is not dict or set(value) != {"source", "snapshot"}:
        raise SchemaControlError("request_apply_candidate_invalid")
    if value.get("source") not in {"trusted_snapshot", "live_check"}:
        raise SchemaControlError("request_apply_candidate_invalid")
    snapshot = value.get("snapshot")
    if type(snapshot) is not dict:
        raise SchemaControlError("request_apply_candidate_invalid")
    compact = {"available", "fresh", "age_seconds", "fresh_for_seconds"}
    full = compact | {"version", "commit_short", "provider"}
    snapshot_fields = frozenset(snapshot)
    if snapshot_fields not in {frozenset(compact), frozenset(full)}:
        raise SchemaControlError("request_apply_candidate_invalid")
    if (
        type(snapshot.get("available")) is not bool
        or type(snapshot.get("fresh")) is not bool
        or (
            snapshot.get("age_seconds") is not None
            and (
                type(snapshot["age_seconds"]) is not int
                or snapshot["age_seconds"] < 0
                or snapshot["age_seconds"] > 315_360_000
            )
        )
        or type(snapshot.get("fresh_for_seconds")) is not int
        or snapshot["fresh_for_seconds"] < 0
        or snapshot["fresh_for_seconds"] > 86_400
    ):
        raise SchemaControlError("request_apply_candidate_invalid")
    if snapshot_fields == frozenset(compact):
        if (
            value["source"] != "live_check"
            or snapshot["available"] is not False
        ):
            raise SchemaControlError("request_apply_candidate_invalid")
        return
    for key, max_length in (
        ("version", 80),
        ("commit_short", 12),
        ("provider", 80),
    ):
        item = snapshot.get(key)
        if item is not None:
            exact_string(
                item,
                code="request_apply_candidate_invalid",
                max_length=max_length,
            )


def _validate_requested_by(
    value: Any,
    *,
    current: bool,
) -> None:
    expected = (
        {"user_id", "username", "role", "ip_address", "user_agent"}
        if current
        else {"user_id", "role"}
    )
    if type(value) is not dict or set(value) != expected:
        raise SchemaControlError("request_actor_fields_invalid")
    user_id = value.get("user_id")
    if current:
        if (
            type(user_id) is not int
            or user_id <= 0
            or user_id > 9_223_372_036_854_775_807
        ):
            raise SchemaControlError("request_actor_id_invalid")
        username = exact_string(
            value.get("username"),
            code="request_actor_identity_invalid",
            max_length=100,
        )
        if not SAFE_SUBJECT_RE.fullmatch(username):
            raise SchemaControlError("request_actor_identity_invalid")
        for key, max_length in (("ip_address", 100), ("user_agent", 300)):
            item = value.get(key)
            if item is not None:
                exact_string(
                    item,
                    code="request_actor_identity_invalid",
                    max_length=max_length,
                    allow_empty=True,
                )
    else:
        if not (
            type(user_id) is int
            and 0 < user_id <= 9_223_372_036_854_775_807
        ) and not (
            type(user_id) is str
            and 0 < len(user_id) <= 20
            and user_id.isdigit()
            and int(user_id) > 0
        ):
            raise SchemaControlError("request_actor_id_invalid")
    role = exact_string(
        value.get("role"),
        code="request_actor_role_invalid",
        max_length=50,
    )
    if role not in ALLOWED_ROLES:
        raise SchemaControlError("request_actor_role_invalid")


def validate_update_request(request: dict[str, Any]) -> str:
    if type(request) is not dict:
        raise SchemaControlError("request_object_invalid")
    schema_version = request.get("schema_version")
    if type(schema_version) is not int or schema_version not in {1, 2}:
        raise SchemaControlError("request_schema_version_invalid")
    keys = set(request)
    if schema_version == 2:
        if keys != CURRENT_REQUEST_FIELDS:
            raise SchemaControlError("request_fields_invalid")
        profile = "current"
    elif keys == LEGACY_MINIMAL_REQUEST_FIELDS:
        profile = "minimal"
    elif keys == LEGACY_HISTORICAL_REQUEST_FIELDS:
        profile = "historical"
    elif keys == LEGACY_SNAPSHOT_REQUEST_FIELDS:
        profile = "snapshot"
    elif keys == LEGACY_TRANSITIONAL_REQUEST_FIELDS:
        profile = "transitional"
    elif keys == SCHEMA_RETRY_REQUEST_FIELDS:
        profile = "schema_retry"
    else:
        raise SchemaControlError("request_fields_invalid")

    request_id = exact_string(
        request.get("request_id"),
        code="request_id_invalid",
        max_length=80,
    )
    if not REQUEST_RE.fullmatch(request_id):
        raise SchemaControlError("request_id_invalid")
    if profile == "current" and not request_id.startswith("update-"):
        raise SchemaControlError("request_id_invalid")
    if (
        request.get("intent") != "apply_update"
        or request.get("confirmed") is not True
    ):
        raise SchemaControlError("request_intent_invalid")
    parse_utc(request.get("requested_at"))
    _validate_request_source(
        request.get("source"),
        minimal_legacy=profile == "minimal",
    )
    if profile != "minimal":
        if (
            request.get("preflight_required") is not True
            or request.get("status_path")
            != "data/update-control/update-status.json"
        ):
            raise SchemaControlError("request_preflight_contract_invalid")
        actor_value = request.get("requested_by")
        current_retry_actor = (
            profile == "schema_retry"
            and type(actor_value) is dict
            and set(actor_value)
            == {
                "user_id",
                "username",
                "role",
                "ip_address",
                "user_agent",
            }
        )
        _validate_requested_by(
            actor_value,
            current=profile == "current" or current_retry_actor,
        )
    if profile in {"current", "snapshot", "transitional"}:
        _validate_apply_candidate(request.get("apply_candidate"))
    if profile in {"current", "transitional"}:
        submission_id = exact_string(
            request.get("submission_id"),
            code="request_submission_id_invalid",
            max_length=36,
        )
        if not re.fullmatch(
            r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-5][0-9a-fA-F]{3}-"
            r"[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}",
            submission_id,
        ):
            raise SchemaControlError("request_submission_id_invalid")
    if profile == "schema_retry":
        retry_of = exact_string(
            request.get("retry_of_request_id"),
            code="retry_request_identity_invalid",
            max_length=80,
        )
        attempt_id = exact_string(
            request.get("migration_attempt_id"),
            code="retry_request_identity_invalid",
            max_length=64,
        )
        if (
            not REQUEST_RE.fullmatch(retry_of)
            or retry_of == request_id
            or not ATTEMPT_RE.fullmatch(attempt_id)
            or not request_id.startswith("update-")
        ):
            raise SchemaControlError("retry_request_identity_invalid")
    return profile


def validate_terminal_update_request(request: dict[str, Any]) -> str:
    """Validate completed evidence, including one historical actor form.

    A schema-v1 historical request written by the pre-v2 updater could contain
    the five-field actor snapshot while retaining a string user id. That form
    is accepted only after the resolver binds it to a completed control row;
    active update admission remains strict.
    """
    try:
        return validate_update_request(request)
    except SchemaControlError as strict_error:
        if (
            type(request) is not dict
            or request.get("schema_version") != 1
            or set(request) != LEGACY_HISTORICAL_REQUEST_FIELDS
        ):
            raise strict_error
        actor = request.get("requested_by")
        current_actor_fields = {
            "user_id",
            "username",
            "role",
            "ip_address",
            "user_agent",
        }
        if type(actor) is not dict or set(actor) != current_actor_fields:
            raise strict_error
        raw_user_id = actor.get("user_id")
        if (
            type(raw_user_id) is int
            and 0 < raw_user_id <= 9_223_372_036_854_775_807
        ):
            normalized_user_id = raw_user_id
        elif (
            type(raw_user_id) is str
            and 0 < len(raw_user_id) <= 20
            and raw_user_id.isdigit()
            and int(raw_user_id) > 0
        ):
            normalized_user_id = int(raw_user_id)
        else:
            raise strict_error
        normalized_actor = dict(actor)
        normalized_actor["user_id"] = normalized_user_id
        _validate_requested_by(normalized_actor, current=True)

        legacy_request = dict(request)
        legacy_request["requested_by"] = {
            "user_id": raw_user_id,
            "role": actor.get("role"),
        }
        return validate_update_request(legacy_request)


def read_regular_json(
    path: Path,
    *,
    required: bool = True,
) -> dict[str, Any] | None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        if not required:
            return None
        raise SchemaControlError(f"{path.name}_missing")
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise SchemaControlError(f"{path.name}_not_regular")
    if info.st_size <= 1 or info.st_size > MAX_CONTROL_BYTES:
        raise SchemaControlError(f"{path.name}_size_invalid")
    with path.open("rb") as handle:
        raw = handle.read(MAX_CONTROL_BYTES + 1)
    if len(raw) > MAX_CONTROL_BYTES:
        raise SchemaControlError(f"{path.name}_too_large")
    try:
        return load_json_bytes(raw)
    except SchemaControlError as exc:
        raise SchemaControlError(
            f"{path.name}_{str(exc)}"
        ) from exc


def control_key() -> bytes:
    if len(JWT_SECRET) < 16:
        raise SchemaControlError("control_secret_unavailable")
    return hmac.new(
        JWT_SECRET.encode("utf-8"),
        b"KMVMS|stage660128|failure-control|v1",
        hashlib.sha256,
    ).digest()


def sign_payload(payload: dict[str, Any]) -> dict[str, Any]:
    signature = hmac.new(
        control_key(),
        canonical_bytes(payload),
        hashlib.sha256,
    ).hexdigest()
    return {
        "schema_version": 1,
        "payload": payload,
        "signature": signature,
    }


def read_signed(
    path: Path,
    *,
    required: bool = True,
) -> dict[str, Any] | None:
    envelope = read_regular_json(path, required=required)
    if envelope is None:
        return None
    if set(envelope) != {"schema_version", "payload", "signature"}:
        raise SchemaControlError(f"{path.name}_envelope_fields_invalid")
    payload = envelope.get("payload")
    signature = envelope.get("signature")
    if (
        type(envelope.get("schema_version")) is not int
        or envelope["schema_version"] != 1
        or type(payload) is not dict
        or type(signature) is not str
        or not re.fullmatch(r"[0-9a-f]{64}", signature)
    ):
        raise SchemaControlError(f"{path.name}_envelope_invalid")
    expected = hmac.new(
        control_key(),
        canonical_bytes(payload),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(signature, expected):
        raise SchemaControlError(f"{path.name}_signature_invalid")
    return payload


def atomic_write(path: Path, payload: dict[str, Any]) -> None:
    rendered = (
        json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            indent=2,
            allow_nan=False,
        ).encode("utf-8")
        + b"\n"
    )
    if len(rendered) > MAX_CONTROL_BYTES:
        raise SchemaControlError("control_output_too_large")
    path.parent.mkdir(parents=True, exist_ok=True)
    parent = os.lstat(path.parent)
    if stat.S_ISLNK(parent.st_mode) or not stat.S_ISDIR(parent.st_mode):
        raise SchemaControlError("control_root_invalid")
    fd, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(rendered)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def write_signed(path: Path, payload: dict[str, Any]) -> None:
    atomic_write(path, sign_payload(payload))


def _schema_history_validator() -> SchemaHistoryValidator:
    return SchemaHistoryValidator(
        TARGET_SCHEMA_VERSION, PRODUCTION_MIGRATIONS,
    )


def _schema_transition_compatibility() -> SchemaTransitionCompatibility:
    return SchemaTransitionCompatibility(
        TARGET_SCHEMA_VERSION, TARGET_SHAPE_FINGERPRINTS, REGISTRY_FINGERPRINT, PRODUCTION_MIGRATIONS, current_schema_version, database_shape_fingerprint, expected_source_lineage,
    )


def _schema_attempt_store() -> SchemaAttemptStore:
    return SchemaAttemptStore(
        inventory_bound_source_token, transition_attempt_id, naive_utc_now, bounded_details,
    )


def _schema_stage_receipts() -> SchemaStageReceipts:
    return SchemaStageReceipts(
        TARGET_SCHEMA_VERSION, MAX_DETAILS_BYTES, REQUEST_RE, ATTEMPT_RE, classify_retry, exact_string, parse_utc, utc_now, write_signed,
    )


def _schema_execution_status() -> SchemaExecutionStatus:
    return SchemaExecutionStatus(
        UPDATE_STATUS_PATH, MAX_CONTROL_BYTES, KNOWN_UPDATE_STATUSES, REQUEST_RE, UNBOUND_STATUS_SENTINEL_KEY_SETS, UNBOUND_STATUS_SENTINEL_STATUSES, SCHEMA_COMPLETED_ACTIVATION_STATUSES, SCHEMA_MUTATION_UPDATE_STATUSES, LEGACY_STATUS_VERSION_FROM_REQUEST_PROFILES, COMMIT_RE, load_json_bytes, exact_string, parse_utc, validate_terminal_update_request,
    )













def _regular_file_presence(path: Path) -> bool:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise SchemaControlError(
            f"schema_authority_{path.name}_not_regular"
        )
    return True


def schema_execution_authority_presence() -> dict[str, bool]:
    return {
        "request": _regular_file_presence(REQUEST_PATH),
        "pre_overlay_identity": _regular_file_presence(
            PRE_OVERLAY_IDENTITY_PATH
        ),
        "auth_snapshot": _regular_file_presence(AUTH_PATH),
        "control_bootstrap_receipt": _regular_file_presence(
            CONTROL_BOOTSTRAP_RECEIPT_PATH
        ),
        "preparation_receipt": _regular_file_presence(
            PREPARATION_RECEIPT_PATH
        ),
        "recovery_receipt": _regular_file_presence(
            RECOVERY_RECEIPT_PATH
        ),
        "gate_receipt": _regular_file_presence(GATE_RECEIPT_PATH),
        "retry_admission": _regular_file_presence(
            RETRY_ADMISSION_PATH
        ),
    }




def is_empty_fresh_install(db: Session) -> bool:
    authority = schema_execution_authority_presence()
    return not any(authority.values()) and database_is_empty(db)




def _validate_fresh_target_history(
    histories: list[SchemaMigrationHistory],
    state: SchemaVersionState,
    controls: list[SchemaMigrationControl],
    attempts: list[SchemaMigrationAttempt],
) -> None:
    return _schema_history_validator()._validate_fresh_target_history(histories, state, controls, attempts)


def _known_history_migrations() -> dict[str, Any]:
    return _schema_history_validator()._known_history_migrations()


def validate_released_source_history(
    db: Session | None,
    *,
    source_schema_version: int,
    allow_target_rows: bool,
    histories: Iterable[SchemaMigrationHistory] | None = None,
) -> dict[str, int]:
    return _schema_history_validator().validate_released_source_history(db, source_schema_version=source_schema_version, allow_target_rows=allow_target_rows, histories=histories)


def _attempt_inventory_source_evidence(
    attempt: SchemaMigrationAttempt,
) -> tuple[str, str] | None:
    details = getattr(attempt, "details", None)
    if type(details) is not dict:
        return None
    identity = details.get("source_identity")
    if type(identity) is not dict or set(identity) != {
        "identity_mode",
        "slot_id",
        "inventory_sha256",
    }:
        return None
    slot_id = identity.get("slot_id")
    inventory_sha256 = identity.get("inventory_sha256")
    installed_commit = str(getattr(attempt, "installed_commit", "") or "").lower()
    if (
        identity.get("identity_mode") != "inventory_bound"
        or type(slot_id) is not str
        or not re.fullmatch(r"initial-[0-9a-f]{64}", slot_id)
        or type(inventory_sha256) is not str
        or not re.fullmatch(r"[0-9a-f]{64}", inventory_sha256)
        or installed_commit
        != inventory_bound_source_token(slot_id, inventory_sha256)
    ):
        return None
    return slot_id, inventory_sha256


def _installed_source_identity_is_valid(
    *,
    installed_version: str,
    installed_commit: str,
    request_id: str,
    fencing_generation: int,
    attempts: list[SchemaMigrationAttempt],
) -> bool:
    expected_commit = SOURCE_TAG_COMMITS.get(installed_version)
    if expected_commit == installed_commit:
        return True
    current_attempts = [
        attempt
        for attempt in attempts
        if attempt.fencing_generation == fencing_generation
        and attempt.request_id == request_id
    ]
    if not current_attempts or any(
        str(attempt.installed_version or "") != installed_version
        or str(attempt.installed_commit or "").lower() != installed_commit
        for attempt in current_attempts
    ):
        return False
    evidence = {
        _attempt_inventory_source_evidence(attempt)
        for attempt in current_attempts
    }
    return None not in evidence and len(evidence) == 1


def _validate_terminal_control(
    controls: list[SchemaMigrationControl],
    attempts: list[SchemaMigrationAttempt],
    *,
    expected_state: str = "completed",
    expected_schema_version: int | None = None,
) -> SchemaMigrationControl:
    target_schema = TARGET_SCHEMA_VERSION if expected_schema_version is None else expected_schema_version
    if expected_state not in {"completed", "failed"}:
        raise SchemaControlError(
            "no_active_terminal_control_expected_state_invalid"
        )
    if len(controls) != 1 or controls[0].id != CURRENT_STATE_ID:
        raise SchemaControlError(
            "no_active_terminal_control_count_invalid"
        )
    row = controls[0]
    _validate_historical_target_binding(row.target_release, row.target_commit, target_schema)
    expected_schema = SOURCE_SCHEMA_VERSIONS.get(row.installed_version)
    expected_shapes = set(
        SOURCE_SHAPE_FINGERPRINT_ALTERNATES.get(
            row.installed_version,
            frozenset(),
        )
    )
    primary_shape = SOURCE_SHAPE_FINGERPRINTS.get(
        row.installed_version
    )
    if primary_shape:
        expected_shapes.add(primary_shape)
    expected_plan = plan_fingerprint(
        installed_version=row.installed_version,
        installed_commit=row.installed_commit.lower(),
        source_schema_version=row.source_schema_version,
        source_shape_fingerprint=row.source_shape_fingerprint,
        target_release=row.target_release,
        target_commit=row.target_commit.lower(),
        registry_fingerprint_value=row.registry_fingerprint,
        target_schema_version=target_schema,
    )
    if (
        row.state != expected_state
        or row.target_schema_version != target_schema
        or not re.fullmatch(
            r"[0-9a-f]{64}",
            str(row.registry_fingerprint or ""),
        )
        or row.control_definition_fingerprint
        != CONTROL_DEFINITION_FINGERPRINT
        or not _installed_source_identity_is_valid(
            installed_version=row.installed_version,
            installed_commit=row.installed_commit.lower(),
            request_id=row.request_id,
            fencing_generation=int(row.fencing_generation),
            attempts=attempts,
        )
        or expected_schema != row.source_schema_version
        or row.source_shape_fingerprint not in expected_shapes
        or row.plan_fingerprint != expected_plan
        or not REQUEST_RE.fullmatch(row.request_id)
        or not ATTEMPT_RE.fullmatch(row.owner_attempt_id)
        or not COMMIT_RE.fullmatch(row.target_commit)
        or row.fencing_generation < 1
    ):
        raise SchemaControlError(
            "no_active_terminal_control_invalid"
        )
    return row


def _validate_migrated_target_history(
    histories: list[SchemaMigrationHistory],
    control: SchemaMigrationControl,
    attempts: list[SchemaMigrationAttempt],
    *,
    expected_schema_version: int | None = None,
) -> None:
    target_schema = TARGET_SCHEMA_VERSION if expected_schema_version is None else expected_schema_version
    validate_released_source_history(
        None,
        source_schema_version=control.source_schema_version,
        allow_target_rows=True,
        histories=histories,
    )
    seen: set[tuple[str, str]] = set()
    known = _known_history_migrations()
    baseline_count = 0
    observed_runner: set[str] = set()
    preparation_count = 0
    for row in histories:
        identity = (row.migration_id, row.source)
        if identity in seen:
            raise SchemaControlError(
                "no_active_target_history_duplicate"
            )
        seen.add(identity)
        if (
            row.baseline_id != CURRENT_BASELINE_ID
            or row.error_summary is not None
        ):
            raise SchemaControlError(
                "no_active_target_history_metadata_invalid"
            )
        if row.source != MIGRATION_SOURCE:
            baseline_count += 1
            if (
                baseline_count != 1
                or type(row.schema_version) is not int
                or not 1 <= row.schema_version <= target_schema
                or row.migration_id != f"{CURRENT_BASELINE_ID}_schema_v{row.schema_version}"
                or row.previous_version is not None
                or row.target_version != row.schema_version
                or row.status not in SAFE_STATUSES
                or row.source
                not in {"fresh_create_all", "adopted_existing_db"}
            ):
                raise SchemaControlError(
                    "no_active_target_baseline_history_invalid"
                )
            continue
        if (
            row.migration_id
            == STAGE660128_REMEDIATION_COMPATIBILITY_PREPARATION.preparation_id
        ):
            preparation_count += 1
            if (
                preparation_count != 1
                or row.status != "applied"
                or row.previous_version not in {5, 6, 7}
                or row.target_version != row.previous_version
                or row.schema_version != row.previous_version
                or row.checksum
                != preparation_definition_fingerprint(
                    STAGE660128_REMEDIATION_COMPATIBILITY_PREPARATION
                )
            ):
                raise SchemaControlError(
                    "no_active_target_preparation_history_invalid"
                )
            continue
        migration = known.get(row.migration_id)
        if (
            migration is None
            or migration.to_version > target_schema
            or row.status != "applied"
            or row.previous_version != migration.from_version
            or row.target_version != migration.to_version
            or row.schema_version != migration.to_version
        ):
            raise SchemaControlError(
                "no_active_target_migration_history_invalid"
            )
        if (
            migration.to_version > control.source_schema_version
            and row.checksum
            != migration_definition_fingerprint(migration)
        ):
            raise SchemaControlError(
                "no_active_target_migration_checksum_invalid"
            )
        if (
            migration.to_version <= control.source_schema_version
            and row.checksum is not None
            and row.checksum
            != migration_definition_fingerprint(migration)
        ):
            raise SchemaControlError(
                "no_active_legacy_migration_checksum_invalid"
            )
        observed_runner.add(row.migration_id)
    if baseline_count != 1:
        raise SchemaControlError(
            "no_active_target_baseline_history_missing"
        )
    expected_path = PRODUCTION_MIGRATIONS.path(
        control.source_schema_version,
        target_schema,
    )
    expected_ids = {
        migration.migration_id for migration in expected_path
    }
    if (
        len(expected_ids) != len(expected_path)
        or not expected_ids.issubset(observed_runner)
    ):
        raise SchemaControlError(
            "no_active_target_history_lineage_incomplete"
        )

    applied_by_lineage = {
        (attempt.migration_id, attempt.definition_fingerprint)
        for attempt in attempts
        if attempt.status == "applied"
    }
    current_generation = int(control.fencing_generation)
    historical_groups: dict[
        tuple[str, str, str, str, str, str, str, str],
        list[SchemaMigrationAttempt],
    ] = {}
    for attempt in attempts:
        if attempt.migration_id == CONTROL_BOOTSTRAP_MIGRATION_ID:
            expected_definition = CONTROL_DEFINITION_FINGERPRINT
        elif (
            attempt.migration_id
            == STAGE660128_REMEDIATION_COMPATIBILITY_PREPARATION.preparation_id
        ):
            expected_definition = preparation_definition_fingerprint(
                STAGE660128_REMEDIATION_COMPATIBILITY_PREPARATION
            )
        else:
            migration = known.get(attempt.migration_id)
            expected_definition = (
                migration_definition_fingerprint(migration)
                if migration is not None
                else None
            )
        if (
            attempt.status in {"started", "interrupted"}
            or not ATTEMPT_RE.fullmatch(attempt.attempt_id)
            or not ATTEMPT_RE.fullmatch(attempt.admission_attempt_id)
            or not REQUEST_RE.fullmatch(attempt.request_id)
            or attempt.fencing_generation < 1
            or attempt.fencing_generation > current_generation
            or expected_definition is None
            or attempt.definition_fingerprint != expected_definition
        ):
            raise SchemaControlError(
                "no_active_target_attempt_ambiguous"
            )
        if attempt.fencing_generation == current_generation:
            if (
                attempt.admission_attempt_id
                != control.owner_attempt_id
                or attempt.request_id != control.request_id
                or attempt.installed_version != control.installed_version
                or str(attempt.installed_commit or "").lower()
                != control.installed_commit.lower()
                or attempt.target_release != control.target_release
                or attempt.target_commit.lower()
                != control.target_commit.lower()
                or attempt.registry_fingerprint
                != control.registry_fingerprint
                or attempt.plan_fingerprint != control.plan_fingerprint
            ):
                raise SchemaControlError(
                    "no_active_target_attempt_binding_invalid"
                )
        else:
            expected_installed_commit = SOURCE_TAG_COMMITS.get(
                str(attempt.installed_version or "")
            )
            inventory_source = _attempt_inventory_source_evidence(
                attempt
            )
            if (
                (
                    attempt.installed_commit != expected_installed_commit
                    and inventory_source is None
                )
                or not re.fullmatch(
                    r"[A-Za-z0-9][A-Za-z0-9._+-]{0,79}",
                    str(attempt.target_release or ""),
                )
                or not COMMIT_RE.fullmatch(
                    str(attempt.target_commit or "")
                )
                or not re.fullmatch(
                    r"[0-9a-f]{64}",
                    str(attempt.registry_fingerprint or ""),
                )
                or not re.fullmatch(
                    r"[0-9a-f]{64}",
                    str(attempt.plan_fingerprint or ""),
                )
            ):
                raise SchemaControlError(
                    "no_active_historical_attempt_lineage_invalid"
                )
            binding = (
                str(attempt.installed_version),
                str(attempt.installed_commit),
                *(inventory_source or ("", "")),
                str(attempt.target_release),
                str(attempt.target_commit).lower(),
                str(attempt.registry_fingerprint),
                str(attempt.plan_fingerprint),
            )
            historical_groups.setdefault(binding, []).append(attempt)
        if attempt.status == "applied":
            if (
                attempt.completed_at is None
                or attempt.after_shape_fingerprint is None
                or attempt.failure_class is not None
                or attempt.failure_summary is not None
                or bool(attempt.resumable)
            ):
                raise SchemaControlError(
                    "no_active_target_applied_attempt_invalid"
                )
        elif (
            attempt.status in {"failed", "blocked"}
            and (
                attempt.migration_id,
                attempt.definition_fingerprint,
            )
            not in applied_by_lineage
        ):
            raise SchemaControlError(
                "no_active_target_terminal_attempt_unresolved"
            )
    for binding, group in historical_groups.items():
        (
            installed_version,
            installed_commit,
            _source_slot_id,
            _source_inventory_sha256,
            target_release,
            target_commit,
            registry_fingerprint,
            stored_plan,
        ) = binding
        source_schema = SOURCE_SCHEMA_VERSIONS[installed_version]
        source_shapes = {
            SOURCE_SHAPE_FINGERPRINTS[installed_version],
            *SOURCE_SHAPE_FINGERPRINT_ALTERNATES.get(
                installed_version,
                frozenset(),
            ),
        }
        source_attempts = [
            attempt
            for attempt in group
            if attempt.previous_version == source_schema
            and attempt.before_shape_fingerprint in source_shapes
        ]
        if not source_attempts:
            raise SchemaControlError(
                "no_active_historical_attempt_plan_unverifiable"
            )
        expected_plans = {
            plan_fingerprint(
                installed_version=installed_version,
                installed_commit=installed_commit,
                source_schema_version=source_schema,
                source_shape_fingerprint=attempt.before_shape_fingerprint,
                target_release=target_release,
                target_commit=target_commit,
                registry_fingerprint_value=registry_fingerprint,
                target_schema_version=SOURCE_SCHEMA_VERSIONS.get(target_release),
            )
            for attempt in source_attempts
        }
        expected_target_commit = SOURCE_TAG_COMMITS.get(target_release)
        if (
            expected_target_commit is None
            or target_commit != expected_target_commit
            or expected_plans != {stored_plan}
        ):
            raise SchemaControlError(
                "no_active_historical_attempt_plan_invalid"
            )
    for migration in expected_path:
        lineage = (
            migration.migration_id,
            migration_definition_fingerprint(migration),
        )
        if lineage not in applied_by_lineage:
            raise SchemaControlError(
                "no_active_target_attempt_lineage_incomplete"
            )


def validate_exact_target_noop(
    db: Session,
    *,
    expected_control_state: str = "completed",
    expected_schema_version: int | None = None,
) -> None:
    target_schema = TARGET_SCHEMA_VERSION if expected_schema_version is None else expected_schema_version
    if type(target_schema) is not int or not 1 <= target_schema <= TARGET_SCHEMA_VERSION:
        raise SchemaControlError("no_active_target_schema_invalid")
    inspector = inspect(db.connection())
    tables = set(inspector.get_table_names(schema="public"))
    required = {"schema_version_state", "schema_migration_history"}
    if not required.issubset(tables):
        raise SchemaControlError(
            "no_active_schema_metadata_missing"
        )
    states = db.query(SchemaVersionState).all()
    if len(states) != 1 or states[0].id != CURRENT_STATE_ID:
        raise SchemaControlError(
            "no_active_schema_current_row_invalid"
        )
    state = states[0]
    if state.schema_version < target_schema:
        raise SchemaControlError("no_active_schema_below_target")
    if state.schema_version > target_schema:
        if target_schema != TARGET_SCHEMA_VERSION:
            raise SchemaControlError("no_active_schema_historical_target_mismatch")
        from app.services.schema_runtime_compatibility import validate_runtime_compatibility
        try:
            validate_runtime_compatibility(db, state, TARGET_SCHEMA_VERSION)
            validate_current_target_schema(db)
        except RuntimeError as exc:
            raise SchemaControlError("no_active_schema_future_target") from exc
        return
    if (
        state.baseline_id != CURRENT_BASELINE_ID
        or state.status not in SAFE_STATUSES
        or state.source not in EXACT_TARGET_STATE_SOURCES
    ):
        raise SchemaControlError(
            "no_active_schema_state_invalid"
        )

    has_control = "schema_migration_control" in tables
    has_attempts = "schema_migration_attempts" in tables
    if has_control != has_attempts:
        raise SchemaControlError(
            "no_active_migration_control_partial_shape"
        )
    controls = (
        db.query(SchemaMigrationControl).all()
        if has_control
        else []
    )
    attempts = (
        db.query(SchemaMigrationAttempt).all()
        if has_attempts
        else []
    )
    histories = (
        db.query(SchemaMigrationHistory)
        .order_by(SchemaMigrationHistory.id.asc())
        .all()
    )
    if state.source == "fresh_create_all":
        SchemaHistoryValidator(target_schema, PRODUCTION_MIGRATIONS)._validate_fresh_target_history(
            histories,
            state,
            controls,
            attempts,
        )
    else:
        control = _validate_terminal_control(
            controls,
            attempts,
            expected_state=expected_control_state,
            expected_schema_version=target_schema,
        )
        _validate_migrated_target_history(
            histories,
            control,
            attempts,
            expected_schema_version=target_schema,
        )
    if target_schema != TARGET_SCHEMA_VERSION:
        # This proves a completed source before a *new* admission. It does not
        # authorize the new migration or accept an arbitrary physical shape.
        migration = PRODUCTION_MIGRATIONS.canonical_for_edge(target_schema - 1, target_schema)
        if migration is None:
            raise SchemaControlError("no_active_historical_schema_definition_missing")
        try:
            migration.verify(db)
        except Exception as exc:
            raise SchemaControlError("no_active_target_semantic_validation_failed") from exc
        known_shapes = {
            shape
            for version, schema in SOURCE_SCHEMA_VERSIONS.items() if schema == target_schema
            for shape in (SOURCE_SHAPE_FINGERPRINTS.get(version),
                          *SOURCE_SHAPE_FINGERPRINT_ALTERNATES.get(version, ())) if shape
        }
        if database_shape_fingerprint(db) not in known_shapes:
            raise SchemaControlError("no_active_target_shape_fingerprint_mismatch")
        return
    try:
        validate_current_target_schema(db)
    except Exception as exc:
        raise SchemaControlError(
            "no_active_target_semantic_validation_failed"
        ) from exc
    exact, _fingerprint = target_shape_is_exact(db)
    if not exact:
        raise SchemaControlError(
            "no_active_target_shape_fingerprint_mismatch"
        )


def _schema_control_row_for_execution(
    db: Session,
) -> SchemaMigrationControl | None:
    inspector = inspect(db.connection())
    has_control = inspector.has_table("schema_migration_control")
    has_attempts = inspector.has_table("schema_migration_attempts")
    if has_control != has_attempts:
        raise SchemaControlError(
            "schema_execution_migration_control_partial_shape"
        )
    if not has_control:
        return None
    rows = db.query(SchemaMigrationControl).all()
    if not rows:
        return None
    if len(rows) != 1 or rows[0].id != CURRENT_STATE_ID:
        raise SchemaControlError(
            "schema_execution_migration_control_count_invalid"
        )
    if rows[0].state not in {
        "prepared",
        "recovering",
        "migrating",
        "completed",
        "failed",
    }:
        raise SchemaControlError(
            "schema_execution_migration_control_state_invalid"
        )
    return rows[0]


def _read_update_status_for_execution() -> dict[str, Any] | None:
    return _schema_execution_status()._read_update_status_for_execution()


def _observe_update_status_for_execution() -> ExecutionStatusObservation:
    try:
        return ExecutionStatusObservation(
            payload=_read_update_status_for_execution(),
        )
    except SchemaControlError as exc:
        subtype = getattr(exc, "subtype", None)
        if subtype not in {
            "non_regular",
            "symlink",
            "malformed_json",
            "schema_invalid",
            "status_unrecognized",
            "request_invalid",
        }:
            subtype = "malformed_json"
        return ExecutionStatusObservation(
            payload=None,
            invalid_subtype=subtype,
        )




def _is_exact_unbound_status_sentinel(
    payload: dict[str, Any],
) -> bool:
    return _schema_execution_status()._is_exact_unbound_status_sentinel(payload)


def _status_has_operation_authority(
    payload: dict[str, Any],
) -> bool:
    return _schema_execution_status()._status_has_operation_authority(payload)


def _validate_matching_active_update_status(
    payload: dict[str, Any],
    *,
    request_id: str,
    request_profile: str,
    request_target_version: str | None,
    target_release: str,
    target_commit: str,
    schema_completed: bool = False,
) -> None:
    return _schema_execution_status()._validate_matching_active_update_status(payload, request_id=request_id, request_profile=request_profile, request_target_version=request_target_version, target_release=target_release, target_commit=target_commit, schema_completed=schema_completed)


def _status_target_version_is_bound(
    payload: dict[str, Any],
    *,
    request_profile: str,
    request_target_version: str | None,
    target_release: str,
) -> bool:
    return _schema_execution_status()._status_target_version_is_bound(payload, request_profile=request_profile, request_target_version=request_target_version, target_release=target_release)


def _validate_matching_completed_update_status(
    payload: dict[str, Any],
    *,
    context: UpdateContext,
) -> None:
    return _schema_execution_status()._validate_matching_completed_update_status(payload, context=context)


def _validate_terminal_auth_snapshot(
    *,
    context: UpdateContext,
    generation: int,
) -> None:
    payload = read_signed(AUTH_PATH)
    assert payload is not None
    expected = {
        "schema_version",
        "request_id",
        "target_version",
        "target_commit",
        "actor_subject",
        "actor_user_id",
        "actor_role",
        "permission",
        "issued_at",
        "expires_at",
        "fencing_generation",
    }
    if (
        set(payload) not in (expected, expected | {"target_schema_version"})
        or ("target_schema_version" in payload and (type(payload["target_schema_version"]) is not int or payload["target_schema_version"] != TARGET_SCHEMA_VERSION))
        or type(payload.get("schema_version")) is not int
        or payload["schema_version"] != 1
        or payload.get("request_id") != context.request_id
        or payload.get("target_version") != context.target_release
        or payload.get("target_commit") != context.target_commit
        or payload.get("fencing_generation") != generation
        or type(payload.get("fencing_generation")) is not int
        or payload.get("permission") != "manage_settings"
    ):
        raise SchemaControlError(
            "schema_execution_terminal_auth_binding_invalid"
        )
    actor_subject = exact_string(
        payload.get("actor_subject"),
        code="schema_execution_terminal_auth_actor_invalid",
        max_length=100,
    )
    actor_user_id = exact_string(
        payload.get("actor_user_id"),
        code="schema_execution_terminal_auth_actor_invalid",
        max_length=20,
    )
    actor_role = exact_string(
        payload.get("actor_role"),
        code="schema_execution_terminal_auth_actor_invalid",
        max_length=50,
    )
    if (
        not SAFE_SUBJECT_RE.fullmatch(actor_subject)
        or not actor_user_id.isdigit()
        or int(actor_user_id) <= 0
        or actor_role not in ALLOWED_ROLES
    ):
        raise SchemaControlError(
            "schema_execution_terminal_auth_actor_invalid"
        )
    requested_by = context.request.get("requested_by")
    if type(requested_by) is dict:
        if (
            str(requested_by.get("user_id") or "") != actor_user_id
            or requested_by.get("role") != actor_role
            or (
                requested_by.get("username") is not None
                and requested_by.get("username") != actor_subject
            )
        ):
            raise SchemaControlError(
                "schema_execution_terminal_auth_actor_mismatch"
            )
    issued_at = parse_utc(payload.get("issued_at"))
    expires_at = parse_utc(payload.get("expires_at"))
    if expires_at <= issued_at:
        raise SchemaControlError(
            "schema_execution_terminal_auth_timestamp_invalid"
        )


def _bootstrap_context_from_receipt(
    payload: dict[str, Any],
) -> UpdateContext:
    raw_source_schema = payload.get("source_schema_version")
    return UpdateContext(
        request={},
        request_id=str(payload.get("request_id") or ""),
        admission_attempt_id=str(
            payload.get("admission_attempt_id") or ""
        ),
        target_release=str(payload.get("target_release") or ""),
        target_commit=str(payload.get("target_commit") or ""),
        installed_version=str(payload.get("installed_version") or ""),
        installed_commit=str(payload.get("installed_commit") or ""),
        source_schema_version=(
            raw_source_schema
            if type(raw_source_schema) is int
            else 0
        ),
        source_shape_fingerprint=str(
            payload.get("source_shape_fingerprint") or ""
        ),
        registry_fingerprint=str(
            payload.get("registry_fingerprint") or ""
        ),
        plan_fingerprint=str(payload.get("plan_fingerprint") or ""),
    )


def _validate_persistent_bootstrap_evidence(
    db: Session,
    payload: dict[str, Any],
    *,
    current_generation: int,
    allow_prepared: bool = False,
) -> tuple[UpdateContext, str]:
    receipt_context = _bootstrap_context_from_receipt(payload)
    historical_target = payload.get("target_schema_version")
    _validate_historical_target_binding(receipt_context.target_release, receipt_context.target_commit, historical_target)
    _validate_bootstrap_receipt(payload, context=receipt_context, expected_schema_version=historical_target)
    if historical_target != TARGET_SCHEMA_VERSION:
        expected_plan = plan_fingerprint(
            installed_version=receipt_context.installed_version,
            installed_commit=receipt_context.installed_commit,
            source_schema_version=receipt_context.source_schema_version,
            source_shape_fingerprint=receipt_context.source_shape_fingerprint,
            target_release=receipt_context.target_release,
            target_commit=receipt_context.target_commit,
            registry_fingerprint_value=receipt_context.registry_fingerprint,
            target_schema_version=historical_target,
        )
        if receipt_context.plan_fingerprint != expected_plan:
            raise SchemaControlError("schema_execution_terminal_bootstrap_plan_mismatch")
    receipt_generation = int(payload["fencing_generation"])
    if (
        payload.get("state")
        not in ({"prepared", "adopted"} if allow_prepared else {"adopted"})
        or receipt_generation > current_generation
    ):
        raise SchemaControlError(
            "schema_execution_terminal_bootstrap_receipt_mismatch"
        )
    control_shape = verify_control_shape(db)
    if (
        payload.get("state") == "adopted"
        and payload.get("control_shape_fingerprint") != control_shape
    ):
        raise SchemaControlError(
            "schema_execution_terminal_bootstrap_shape_mismatch"
        )
    bootstrap_attempt_id = transition_attempt_id(
        str(payload["admission_attempt_id"]),
        CONTROL_BOOTSTRAP_MIGRATION_ID,
    )
    attempt = db.get(SchemaMigrationAttempt, bootstrap_attempt_id)
    if (
        attempt is None
        or attempt.status != "applied"
        or attempt.request_id != payload["request_id"]
        or attempt.admission_attempt_id
        != payload["admission_attempt_id"]
        or attempt.migration_id != CONTROL_BOOTSTRAP_MIGRATION_ID
        or attempt.fencing_generation != receipt_generation
        or attempt.previous_version
        != receipt_context.source_schema_version
        or attempt.target_version != receipt_context.source_schema_version
        or attempt.installed_version != receipt_context.installed_version
        or attempt.installed_commit != receipt_context.installed_commit
        or attempt.target_release != receipt_context.target_release
        or attempt.target_commit.lower() != receipt_context.target_commit
        or attempt.registry_fingerprint
        != receipt_context.registry_fingerprint
        or attempt.plan_fingerprint != receipt_context.plan_fingerprint
        or attempt.definition_fingerprint
        != CONTROL_DEFINITION_FINGERPRINT
        or attempt.before_shape_fingerprint
        != receipt_context.source_shape_fingerprint
        or attempt.after_shape_fingerprint != control_shape
        or attempt.failure_class is not None
        or attempt.failure_summary is not None
        or bool(attempt.resumable)
    ):
        raise SchemaControlError(
            "schema_execution_terminal_bootstrap_database_mismatch"
        )
    return receipt_context, control_shape


def _validate_completed_terminal_authority(
    db: Session,
) -> UpdateContext:
    request = read_regular_json(REQUEST_PATH)
    assert request is not None
    validate_terminal_update_request(request)
    request_id = request["request_id"]
    target_release, target_commit = target_identity(
        request,
        terminal_evidence=True,
    )
    context = load_existing_update_context(db, terminal_evidence=True)
    (
        installed_version,
        installed_commit,
        source_schema_version,
        source_shapes,
    ) = expected_source_lineage(
        request_id=request_id,
        target_release=target_release,
        target_commit=target_commit,
    )
    if (
        context.request_id != request_id
        or context.target_release != target_release
        or context.target_commit != target_commit
        or context.installed_version != installed_version
        or context.installed_commit != installed_commit
        or context.source_schema_version != source_schema_version
        or context.source_shape_fingerprint not in source_shapes
    ):
        raise SchemaControlError(
            "schema_execution_terminal_context_mismatch"
        )

    validate_exact_target_noop(db)
    controls = db.query(SchemaMigrationControl).all()
    if len(controls) != 1:
        raise SchemaControlError(
            "schema_execution_terminal_control_count_invalid"
        )
    control = controls[0]
    if (
        control.id != CURRENT_STATE_ID
        or control.state != "completed"
        or control.request_id != context.request_id
        or control.owner_attempt_id != context.admission_attempt_id
        or control.target_release != context.target_release
        or control.target_commit.lower() != context.target_commit
        or control.registry_fingerprint != context.registry_fingerprint
        or control.plan_fingerprint != context.plan_fingerprint
        or control.fencing_generation < 1
    ):
        raise SchemaControlError(
            "schema_execution_terminal_control_binding_invalid"
        )
    generation = int(control.fencing_generation)

    bootstrap_receipt = read_signed(CONTROL_BOOTSTRAP_RECEIPT_PATH)
    assert bootstrap_receipt is not None
    _validate_persistent_bootstrap_evidence(
        db,
        bootstrap_receipt,
        current_generation=generation,
    )

    _validate_terminal_auth_snapshot(
        context=context,
        generation=generation,
    )
    for path in (
        PREPARATION_RECEIPT_PATH,
        RECOVERY_RECEIPT_PATH,
        GATE_RECEIPT_PATH,
    ):
        receipt = read_signed(path)
        assert receipt is not None
        try:
            validate_stage_receipt_payload(
                receipt,
                context=context,
                generation=generation,
                expected_state="completed",
            )
        except SchemaControlError as exc:
            raise SchemaControlError(
                f"schema_execution_terminal_{path.name}_{exc}"
            ) from exc
        if receipt.get("retryable") is not False:
            raise SchemaControlError(
                f"schema_execution_terminal_{path.name}_retry_invalid"
            )

    retry_expected = bool(context.request.get("migration_attempt_id"))
    if retry_expected and not _regular_file_presence(RETRY_ADMISSION_PATH):
        raise SchemaControlError(
            "schema_execution_terminal_retry_authority_mismatch"
        )
    return context


def forward_runtime_startup_noop(db: Session) -> bool:
    # A rollback starts the prepared previous image against a newer *physical*
    # schema. It must not reinterpret the newer request with its older registry
    # or attempt a downgrade. Signed evidence binds completed DDL/history/shape.
    if inspect(db.connection()).has_table("schema_version_state"):
        state = db.get(SchemaVersionState, CURRENT_STATE_ID)
        if state is not None and state.schema_version > TARGET_SCHEMA_VERSION:
            validate_exact_target_noop(db)
            control = _schema_control_row_for_execution(db)
            status = _read_update_status_for_execution()
            if control is not None:
                if (control.state != "completed" or status is None
                    or status.get("status") not in {"completed", "rolling_back", "failed_rolled_back"}
                    or status.get("request_id") != control.request_id):
                    raise SchemaControlError("forward_runtime_startup_authority_invalid")
            elif status is not None and not _is_exact_unbound_status_sentinel(status):
                raise SchemaControlError("forward_runtime_startup_authority_invalid")
            return True
    return False


def resolve_schema_execution_mode(db: Session) -> str:
    if forward_runtime_startup_noop(db):
        return "exact_target_noop"
    status_observation = _observe_update_status_for_execution()
    authority = schema_execution_authority_presence()
    request = authority["request"]
    identity = authority["pre_overlay_identity"]
    pair_state = (
        "complete"
        if request and identity
        else "partial"
        if request != identity
        else "absent"
    )
    _raise_status_observation_error(
        status_observation,
        pair_state=pair_state,
    )
    if request != identity:
        raise SchemaControlError(
            "schema_update_authority_partial"
        )
    if request:
        status_payload = status_observation.payload
        if status_payload is None:
            raise SchemaControlError(
                "schema_execution_status_missing_with_complete_authority_pair"
            )
        if (
            _is_exact_unbound_status_sentinel(status_payload)
            or _status_has_operation_authority(status_payload)
        ):
            raise SchemaControlError(
                "schema_execution_status_contradictory_with_complete_authority_pair"
            )
        request_payload = read_regular_json(REQUEST_PATH)
        assert request_payload is not None
        strict_authority_error: SchemaControlError | None = None
        try:
            request_profile = validate_update_request(request_payload)
            target_release, target_commit = target_identity(request_payload)
        except SchemaControlError as exc:
            strict_authority_error = exc
            request_profile = validate_terminal_update_request(
                request_payload
            )
            target_release, target_commit = target_identity(
                request_payload,
                terminal_evidence=True,
            )
        request_id = request_payload["request_id"]
        control = _schema_control_row_for_execution(db)
        same_terminal_control = bool(
            control is not None
            and control.state == "completed"
            and control.request_id == request_id
            and control.target_release == target_release
            and control.target_commit.lower() == target_commit
        )
        if strict_authority_error is not None and not same_terminal_control:
            raise strict_authority_error
        if same_terminal_control:
            context = _validate_completed_terminal_authority(db)
            status = status_payload["status"]
            status_request_id = status_payload.get("request_id")
            if status_request_id == context.request_id:
                if status == "completed":
                    _validate_matching_completed_update_status(
                        status_payload,
                        context=context,
                    )
                elif status in SCHEMA_COMPLETED_ACTIVATION_STATUSES:
                    # Signed receipts and the real DB were verified above.
                    # Activation still needs to start/verify the target API;
                    # requiring the overall update to be completed deadlocks it.
                    _validate_matching_active_update_status(
                        status_payload,
                        request_id=context.request_id,
                        request_profile=request_profile,
                        request_target_version=request_payload.get("source", {}).get("version"),
                        target_release=context.target_release,
                        target_commit=context.target_commit,
                        schema_completed=True,
                    )
                else:
                    raise SchemaControlError(
                        "schema_execution_terminal_status_contradictory"
                    )
            elif status in ACTIVE_UPDATE_STATUSES:
                raise SchemaControlError(
                    "schema_execution_foreign_active_status"
                )
            else:
                raise SchemaControlError(
                    "schema_execution_status_contradictory_with_complete_authority_pair"
                )
            return "exact_target_noop"

        if (
            control is not None
            and control.request_id == request_id
            and control.state in {"completed", "failed"}
        ):
            raise SchemaControlError(
                "schema_execution_terminal_control_incomplete"
            )
        if (
            control is not None
            and control.request_id != request_id
            and control.state in {"prepared", "recovering", "migrating"}
        ):
            raise SchemaControlError(
                "schema_execution_foreign_control_active"
            )
        request_source = request_payload.get("source")
        request_target_version = (
            request_source.get("version")
            if type(request_source) is dict
            else None
        )
        _validate_matching_active_update_status(
            status_payload,
            request_id=request_id,
            request_profile=request_profile,
            request_target_version=request_target_version,
            target_release=target_release,
            target_commit=target_commit,
        )
        return "authorized_update"
    status_payload = status_observation.payload
    if status_payload is not None:
        status = status_payload["status"]
        if status in ACTIVE_UPDATE_STATUSES:
            raise SchemaControlError(
                "schema_execution_active_status_without_matching_authority_pair"
            )
        if not _is_exact_unbound_status_sentinel(status_payload):
            raise SchemaControlError(
                "schema_execution_status_orphaned"
            )
    orphaned = [
        name
        for name, present in authority.items()
        if name not in {"request", "pre_overlay_identity"} and present
    ]
    if database_is_empty(db):
        if orphaned:
            raise SchemaControlError(
                "schema_update_signed_authority_orphaned"
            )
        return "fresh_install"
    validate_exact_target_noop(db)
    return "exact_target_noop"




def resolve_schema_pipeline_execution_mode(
    db: Session,
    *,
    owned_backend_pid: int | None = None,
) -> str:
    mode = resolve_schema_execution_mode(db)
    if mode != "authorized_update":
        return mode
    wait_for_writer_quiescence(db, owned_backend_pid=owned_backend_pid)
    return resolve_schema_execution_mode(db)


def target_identity(
    request: dict[str, Any],
    *,
    terminal_evidence: bool = False,
) -> tuple[str, str]:
    release = read_regular_json(RELEASE_PATH)
    assert release is not None
    source = request.get("source")
    if type(source) is not dict:
        raise SchemaControlError("request_source_invalid")
    release_fields = set(release)
    if (
        not RELEASE_IDENTITY_REQUIRED_FIELDS.issubset(release_fields)
        or release_fields
        - (
            RELEASE_IDENTITY_REQUIRED_FIELDS
            | RELEASE_IDENTITY_OPTIONAL_NOTE_FIELDS
        )
        or type(release.get("schema_version")) is not int
        or release["schema_version"] != 1
        or release.get("product") != "KM VMS"
        or release.get("release_channel") != "public-github"
        or release.get("source_kind") != "github-release"
        or release.get("source_repo") != "kmishnev87/framebastion-km-vms"
        or release.get("metadata_status")
        not in {"precompose", "partial", "complete"}
    ):
        raise SchemaControlError("release_identity_contract_invalid")
    if terminal_evidence:
        if release.get("metadata_status") != "complete":
            raise SchemaControlError(
                "release_identity_terminal_metadata_incomplete"
            )
        for key, max_length in (
            ("installed_by", 80),
            ("metadata_source", 100),
        ):
            value = exact_string(
                release.get(key),
                code="release_identity_contract_invalid",
                max_length=max_length,
            )
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value):
                raise SchemaControlError(
                    "release_identity_contract_invalid"
                )
    else:
        installed_by = release.get("installed_by")
        metadata_source = release.get("metadata_source")
        established_identity = (
            installed_by
            in {
                "install",
                "in_app_helper",
                "terminal_update",
                "release_cycle_closeout",
            }
            and metadata_source
            in {
                "official_install",
                "official_update",
                "helper",
                "release_cycle_closeout",
            }
        )
        trusted_slot_identity = (
            installed_by == "slot_engine"
            and metadata_source == "trusted_release_slot"
        )
        if not (established_identity or trusted_slot_identity):
            raise SchemaControlError("release_identity_contract_invalid")
    target_commit_value = exact_string(
        source.get("commit"),
        code="request_target_commit_invalid",
        max_length=40,
    )
    release_commit_value = exact_string(
        release.get("commit_sha"),
        code="release_target_commit_invalid",
        max_length=40,
    )
    target_release = exact_string(
        release.get("version"),
        code="release_target_version_missing",
        max_length=80,
    )
    release_ref = exact_string(
        release.get("source_ref"),
        code="release_target_version_invalid",
        max_length=81,
    )
    _validate_release_identity_notes(release)
    parse_utc(release.get("installed_at"))
    valid_release_refs = {f"v{target_release}"}
    if terminal_evidence:
        valid_release_refs.add(target_commit_value.lower())
    if (
        not COMMIT_RE.fullmatch(target_commit_value)
        or not re.fullmatch(r"[0-9a-f]{40}", release_commit_value)
        or release_ref.lower() not in valid_release_refs
    ):
        raise SchemaControlError("request_target_commit_invalid")
    target_commit = target_commit_value.lower()
    release_commit = release_commit_value
    if target_commit != release_commit:
        raise SchemaControlError("release_target_commit_mismatch")
    return target_release, target_commit


def actor_snapshot(
    db: Session,
    request: dict[str, Any],
    *,
    installed_version: str,
    lock_authority: bool = False,
) -> tuple[int, str, str]:
    requested_by = request.get("requested_by")
    if type(requested_by) is not dict:
        raise SchemaControlError("request_actor_missing")
    current_actor_fields = {
        "user_id",
        "username",
        "role",
        "ip_address",
        "user_agent",
    }
    current_actor = (
        request.get("schema_version") == 2
        or set(requested_by) == current_actor_fields
    )
    expected_actor_fields = (
        current_actor_fields if current_actor else {"user_id", "role"}
    )
    if set(requested_by) != expected_actor_fields:
        raise SchemaControlError("request_actor_fields_invalid")
    raw_user_id = requested_by.get("user_id")
    if type(raw_user_id) is int:
        user_id = raw_user_id
    elif (
        type(raw_user_id) is str
        and raw_user_id.isdigit()
        and len(raw_user_id) <= 20
    ):
        user_id = int(raw_user_id)
    else:
        raise SchemaControlError("request_actor_id_invalid")
    if user_id <= 0:
        raise SchemaControlError("request_actor_id_invalid")
    query = "SELECT id, username, role, is_active FROM users WHERE id=:user_id"
    if lock_authority and db.get_bind().dialect.name == "postgresql":
        # Take the role and its revocation generation under the account row lock.
        query += " FOR SHARE"
    row = db.execute(text(query), {"user_id": user_id}).mappings().one_or_none()
    if row is None or not bool(row.get("is_active")):
        raise SchemaControlError("request_actor_unavailable")
    role = row.get("role")
    username = row.get("username")
    if (
        type(role) is not str
        or type(username) is not str
        or role not in ALLOWED_ROLES
        or role != requested_by.get("role")
        or (
            current_actor
            and username != requested_by.get("username")
        )
        or not SAFE_SUBJECT_RE.fullmatch(username)
    ):
        raise SchemaControlError("request_actor_permission_invalid")
    return int(row["id"]), username, role


def _source_identity_payload() -> dict[str, Any]:
    payload = read_regular_json(PRE_OVERLAY_IDENTITY_PATH)
    assert payload is not None
    required = {
        "schema_version",
        "request_id",
        "installed_version",
        "installed_commit",
        "identity_mode",
        "slot_id",
        "inventory_sha256",
        "recorded_at",
    }
    if (
        set(payload) != required
        or type(payload.get("schema_version")) is not int
        or payload["schema_version"] != 1
    ):
        raise SchemaControlError("pre_overlay_identity_fields_invalid")
    request_id = exact_string(
        payload.get("request_id"),
        code="pre_overlay_identity_request_invalid",
        max_length=80,
    )
    installed_version = exact_string(
        payload.get("installed_version"),
        code="pre_overlay_identity_version_invalid",
        max_length=80,
    )
    installed_commit = exact_string(
        payload.get("installed_commit"),
        code="pre_overlay_identity_commit_invalid",
        max_length=40,
    )
    identity_mode = payload.get("identity_mode")
    slot_id = payload.get("slot_id")
    inventory_sha256 = payload.get("inventory_sha256")
    if (
        not REQUEST_RE.fullmatch(request_id)
        or not re.fullmatch(r"[0-9a-f]{40}", installed_commit)
        or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._+-]{0,79}",
            installed_version,
        )
    ):
        raise SchemaControlError("pre_overlay_identity_values_invalid")
    if identity_mode == "trusted_release":
        if slot_id is not None or inventory_sha256 is not None:
            raise SchemaControlError("pre_overlay_identity_values_invalid")
    elif identity_mode == "inventory_bound":
        if (
            type(slot_id) is not str
            or not re.fullmatch(r"initial-[0-9a-f]{64}", slot_id)
            or type(inventory_sha256) is not str
            or not re.fullmatch(r"[0-9a-f]{64}", inventory_sha256)
            or installed_commit
            != inventory_bound_source_token(slot_id, inventory_sha256)
        ):
            raise SchemaControlError("pre_overlay_identity_values_invalid")
    else:
        raise SchemaControlError("pre_overlay_identity_values_invalid")
    parse_utc(payload.get("recorded_at"))
    return payload


def inventory_bound_source_token(
    slot_id: str,
    inventory_sha256: str,
) -> str:
    """Mirror the bridge's non-official schema compatibility token."""

    return hashlib.sha256(
        (
            "km-vms-inventory-bound-source-v1\0"
            f"{slot_id}\0{inventory_sha256}"
        ).encode("ascii")
    ).hexdigest()[:40]


def _update_context_identity_fields(
    *,
    request_id: str,
    installed_version: str,
    installed_commit: str,
) -> dict[str, Any]:
    payload = _source_identity_payload()
    if (
        payload.get("request_id") != request_id
        or payload.get("installed_version") != installed_version
        or payload.get("installed_commit") != installed_commit
    ):
        raise SchemaControlError(
            "pre_overlay_identity_context_mismatch"
        )
    mode = payload.get("identity_mode", "trusted_release")
    if mode == "inventory_bound":
        return {
            "source_identity_mode": mode,
            "source_slot_id": payload.get("slot_id"),
            "source_inventory_sha256": payload.get(
                "inventory_sha256"
            ),
        }
    return {
        "source_identity_mode": "trusted_release",
        "source_slot_id": None,
        "source_inventory_sha256": None,
    }


def expected_source_lineage(
    *,
    request_id: str,
    target_release: str,
    target_commit: str,
) -> tuple[str, str, int, frozenset[str]]:
    payload = _source_identity_payload()
    installed_version = payload["installed_version"]
    installed_commit = payload["installed_commit"]
    inventory_bound = payload.get("identity_mode") == "inventory_bound"
    if payload.get("request_id") != request_id:
        raise SchemaControlError("pre_overlay_identity_request_mismatch")
    same_target = (
        installed_version == target_release
        and (
            installed_commit == target_commit
            or inventory_bound
        )
    )
    if not same_target and (
        installed_version not in SOURCE_SCHEMA_VERSIONS
        or installed_version not in SOURCE_SHAPE_FINGERPRINTS
        or (
            not inventory_bound
            and (
                installed_version not in SOURCE_TAG_COMMITS
                or SOURCE_TAG_COMMITS[installed_version]
                != installed_commit
            )
        )
    ):
        raise SchemaControlError("installed_source_lineage_unsupported")
    expected_schema_version = (
        TARGET_SCHEMA_VERSION
        if same_target
        else SOURCE_SCHEMA_VERSIONS[installed_version]
    )
    primary_shape = (
        TARGET_SHAPE_FINGERPRINT
        if same_target
        else SOURCE_SHAPE_FINGERPRINTS.get(installed_version)
    )
    if not primary_shape:
        raise SchemaControlError("source_shape_evidence_missing")
    expected_shapes = {primary_shape}
    if expected_schema_version == TARGET_SCHEMA_VERSION:
        expected_shapes.update(TARGET_SHAPE_FINGERPRINT_ALTERNATES)
    if not same_target:
        expected_shapes.update(
            SOURCE_SHAPE_FINGERPRINT_ALTERNATES.get(
                installed_version,
                frozenset(),
            )
        )
    return (
        installed_version,
        installed_commit,
        expected_schema_version,
        frozenset(expected_shapes),
    )


def bind_actual_source_database(db: Session, expected_version: int, expected_shapes: frozenset[str]) -> tuple[int, str]:
    return _schema_transition_compatibility().bind_actual_source_database(db, expected_version, expected_shapes)


def validate_source_lineage(
    db: Session,
    *,
    request_id: str,
    target_release: str,
    target_commit: str,
) -> tuple[str, str, int, str]:
    return _schema_transition_compatibility().validate_source_lineage(db, request_id=request_id, target_release=target_release, target_commit=target_commit)


def plan_fingerprint(
    *,
    installed_version: str,
    installed_commit: str,
    source_schema_version: int,
    source_shape_fingerprint: str,
    target_release: str,
    target_commit: str,
    registry_fingerprint_value: str | None = None,
    target_schema_version: int | None = None,
) -> str:
    return _schema_transition_compatibility().plan_fingerprint(installed_version=installed_version, installed_commit=installed_commit, source_schema_version=source_schema_version, source_shape_fingerprint=source_shape_fingerprint, target_release=target_release, target_commit=target_commit, registry_fingerprint_value=registry_fingerprint_value, target_schema_version=target_schema_version)


def admission_attempt_id(request: dict[str, Any], request_id: str) -> str:
    supplied_value = request.get("migration_attempt_id")
    retry_of_value = request.get("retry_of_request_id")
    supplied = (
        supplied_value if type(supplied_value) is str else ""
    )
    retry_of = (
        retry_of_value if type(retry_of_value) is str else ""
    )
    if supplied_value is not None and type(supplied_value) is not str:
        raise SchemaControlError("migration_attempt_id_invalid")
    if retry_of_value is not None and type(retry_of_value) is not str:
        raise SchemaControlError("migration_attempt_id_invalid")
    if supplied:
        if (
            not ATTEMPT_RE.fullmatch(supplied)
            or not REQUEST_RE.fullmatch(retry_of)
            or retry_of == request_id
            or not request_id.startswith("update-")
        ):
            raise SchemaControlError("migration_attempt_id_invalid")
        return supplied
    if retry_of:
        raise SchemaControlError("retry_attempt_id_missing")
    target = request.get("source")
    if type(target) is not dict:
        raise SchemaControlError("request_source_invalid")
    target_commit_value = exact_string(
        target.get("commit"),
        code="request_target_commit_invalid",
        max_length=40,
    )
    if not COMMIT_RE.fullmatch(target_commit_value):
        raise SchemaControlError("request_target_commit_invalid")
    target_commit = target_commit_value.lower()
    return "migration-attempt-" + hashlib.sha256(
        f"{request_id}|{target_commit}|admission".encode("ascii")
    ).hexdigest()[:32]


def validate_retry_admission(
    request: dict[str, Any],
    *,
    request_id: str,
    target_release: str,
    target_commit: str,
    plan_fingerprint_value: str,
) -> None:
    supplied_value = request.get("migration_attempt_id")
    retry_of_value = request.get("retry_of_request_id")
    supplied = supplied_value if type(supplied_value) is str else ""
    retry_of = retry_of_value if type(retry_of_value) is str else ""
    if supplied_value is not None and type(supplied_value) is not str:
        raise SchemaControlError("retry_admission_binding_invalid")
    if retry_of_value is not None and type(retry_of_value) is not str:
        raise SchemaControlError("retry_admission_binding_invalid")
    if not supplied and not retry_of:
        return
    payload = read_signed(RETRY_ADMISSION_PATH)
    assert payload is not None
    required = {
        "schema_version",
        "contract_fingerprint",
        "original_request_id",
        "original_request_fingerprint",
        "request_id",
        "attempt_id",
        "actor_subject",
        "target_version",
        "target_commit",
        "target_schema_version",
        "registry_fingerprint",
        "plan_fingerprint",
        "fencing_generation",
        "retry_request",
        "accepted_at",
    }
    if (
        set(payload) != required
        or type(payload.get("schema_version")) is not int
        or payload["schema_version"] != 1
    ):
        raise SchemaControlError("retry_admission_fields_invalid")
    actor_subject = exact_string(
        payload.get("actor_subject"),
        code="retry_admission_binding_invalid",
        max_length=100,
    )
    payload_target_commit = exact_string(
        payload.get("target_commit"),
        code="retry_admission_binding_invalid",
        max_length=40,
    )
    if (
        payload.get("request_id") != request_id
        or payload.get("attempt_id") != supplied
        or payload.get("original_request_id") != retry_of
        or payload.get("target_version") != target_release
        or not re.fullmatch(r"[0-9a-f]{40}", payload_target_commit)
        or payload_target_commit != target_commit
        or payload.get("target_schema_version") != TARGET_SCHEMA_VERSION
        or type(payload.get("target_schema_version")) is not int
        or payload.get("registry_fingerprint") != REGISTRY_FINGERPRINT
        or payload.get("plan_fingerprint") != plan_fingerprint_value
        or type(payload.get("retry_request")) is not dict
        or payload.get("retry_request") != request
        or type(payload.get("fencing_generation")) is not int
        or payload["fencing_generation"] <= 0
        or not SAFE_SUBJECT_RE.fullmatch(actor_subject)
    ):
        raise SchemaControlError("retry_admission_binding_invalid")
    for key, pattern, max_length in (
        ("request_id", REQUEST_RE, 80),
        ("original_request_id", REQUEST_RE, 80),
        ("attempt_id", ATTEMPT_RE, 64),
    ):
        value = exact_string(
            payload.get(key),
            code="retry_admission_binding_invalid",
            max_length=max_length,
        )
        if not pattern.fullmatch(value):
            raise SchemaControlError("retry_admission_binding_invalid")
    exact_string(
        payload.get("target_version"),
        code="retry_admission_binding_invalid",
        max_length=80,
    )
    for key in (
        "contract_fingerprint",
        "original_request_fingerprint",
        "registry_fingerprint",
        "plan_fingerprint",
    ):
        value = exact_string(
            payload.get(key),
            code=f"retry_admission_{key}_invalid",
            max_length=64,
        )
        if not re.fullmatch(r"[0-9a-f]{64}", value):
            raise SchemaControlError(f"retry_admission_{key}_invalid")
    parse_utc(payload.get("accepted_at"))


def validate_retry_actor(
    request: dict[str, Any],
    *,
    actor_subject: str,
) -> None:
    if not request.get("migration_attempt_id"):
        return
    payload = read_signed(RETRY_ADMISSION_PATH)
    assert payload is not None
    if payload.get("actor_subject") != actor_subject:
        raise SchemaControlError("retry_admission_actor_mismatch")


def transition_attempt_id(
    admission_id: str,
    transition_id: str,
) -> str:
    return "migration-attempt-" + hashlib.sha256(
        f"{admission_id}|{transition_id}".encode("ascii")
    ).hexdigest()[:32]


def load_prebootstrap_update_context(
    db: Session | None = None,
) -> UpdateContext:
    request = read_regular_json(REQUEST_PATH)
    assert request is not None
    validate_update_request(request)
    request_id = request["request_id"]
    target_release, target_commit = target_identity(request)
    (
        installed_version,
        installed_commit,
        source_schema,
        expected_source_shapes,
    ) = expected_source_lineage(
        request_id=request_id,
        target_release=target_release,
        target_commit=target_commit,
    )
    if db is None:
        if len(expected_source_shapes) != 1:
            raise SchemaControlError(
                "source_shape_database_validation_required"
            )
        source_shape = next(iter(expected_source_shapes))
    else:
        source_schema, source_shape = bind_actual_source_database(db, source_schema, expected_source_shapes)
    fingerprint = plan_fingerprint(
        installed_version=installed_version,
        installed_commit=installed_commit,
        source_schema_version=source_schema,
        source_shape_fingerprint=source_shape,
        target_release=target_release,
        target_commit=target_commit,
    )
    validate_retry_admission(
        request,
        request_id=request_id,
        target_release=target_release,
        target_commit=target_commit,
        plan_fingerprint_value=fingerprint,
    )
    return UpdateContext(
        request=request,
        request_id=request_id,
        admission_attempt_id=admission_attempt_id(request, request_id),
        target_release=target_release,
        target_commit=target_commit,
        installed_version=installed_version,
        installed_commit=installed_commit,
        source_schema_version=source_schema,
        source_shape_fingerprint=source_shape,
        registry_fingerprint=REGISTRY_FINGERPRINT,
        plan_fingerprint=fingerprint,
        **_update_context_identity_fields(
            request_id=request_id,
            installed_version=installed_version,
            installed_commit=installed_commit,
        ),
    )


def validate_initial_context_database(
    db: Session,
    *,
    context: UpdateContext,
) -> None:
    return _schema_transition_compatibility().validate_initial_context_database(db, context=context)


def load_initial_update_context(db: Session) -> UpdateContext:
    context = load_prebootstrap_update_context(db)
    validate_initial_context_database(db, context=context)
    return context


def _failed_control_context(row: Mapping[str, Any]) -> UpdateContext:
    return UpdateContext(
        request={},
        request_id=str(row["request_id"]),
        admission_attempt_id=str(row["owner_attempt_id"]),
        target_release=str(row["target_release"]),
        target_commit=str(row["target_commit"]).lower(),
        installed_version=str(row["installed_version"]),
        installed_commit=str(row["installed_commit"]).lower(),
        source_schema_version=int(row["source_schema_version"]),
        source_shape_fingerprint=str(row["source_shape_fingerprint"]),
        registry_fingerprint=str(row["registry_fingerprint"]),
        plan_fingerprint=str(row["plan_fingerprint"]),
    )


def _reconcile_known_false_legacy_gate_failure(
    db: Session,
    row: Mapping[str, Any],
) -> bool:
    if str(row.get("state") or "") != "failed":
        return False
    try:
        context = _failed_control_context(row)
        if (
            SOURCE_TAG_COMMITS.get(context.target_release)
            != context.target_commit
        ):
            return False
        validate_exact_target_noop(
            db,
            expected_control_state="failed",
        )
        current_attempt_count = db.execute(
            text(
                """
                SELECT COUNT(*)
                FROM schema_migration_attempts
                WHERE fencing_generation=:generation
                """
            ),
            {"generation": int(row["fencing_generation"])},
        ).scalar_one()
        if int(current_attempt_count) != 0:
            return False

        for path in (
            PREPARATION_RECEIPT_PATH,
            RECOVERY_RECEIPT_PATH,
        ):
            receipt = read_signed(path)
            assert receipt is not None
            validate_stage_receipt_payload(
                receipt,
                context=context,
                generation=int(row["fencing_generation"]),
                expected_state="completed",
            )
            if receipt.get("retryable") is not False:
                return False

        gate_receipt = read_signed(GATE_RECEIPT_PATH)
        assert gate_receipt is not None
        validate_stage_receipt_payload(
            gate_receipt,
            context=context,
            generation=int(row["fencing_generation"]),
            expected_state="blocked",
        )
        retry_evidence = gate_receipt.get("details", {}).get(
            "retry_evidence"
        )
        retry_evidence_fields = {
            "schema_version",
            "mutation_started",
            "physical_mutation_possible",
            "transaction_rolled_back",
            "rollback_verified",
            "schema_shape_unchanged",
            "history_unchanged",
            "canonical_transition_committed",
            "foreign_state_detected",
        }
        if (
            gate_receipt.get("retryable") is not False
            or gate_receipt.get("error_code")
            != "legacy_migration_history_unknown_id"
            or type(retry_evidence) is not dict
            or set(retry_evidence) != retry_evidence_fields
            or type(retry_evidence.get("schema_version")) is not int
            or retry_evidence["schema_version"] != 1
            or any(
                type(retry_evidence.get(key)) is not bool
                for key in retry_evidence_fields - {"schema_version"}
            )
            or retry_evidence["mutation_started"]
            or retry_evidence["physical_mutation_possible"]
            or not retry_evidence["transaction_rolled_back"]
            or retry_evidence["canonical_transition_committed"]
            or retry_evidence["foreign_state_detected"]
        ):
            return False

        mutation_state = read_regular_json(
            SCHEMA_MUTATION_STATE_PATH,
            required=False,
        )
        if (
            mutation_state is not None
            and mutation_state.get("request_id") == context.request_id
            and (
                set(mutation_state)
                != {
                    "schema_version",
                    "request_id",
                    "target_release",
                    "target_commit",
                    "mutation_started",
                    "state",
                    "backup_id",
                    "updated_at",
                }
                or mutation_state.get("schema_version") != 1
                or mutation_state.get("target_release")
                != context.target_release
                or str(mutation_state.get("target_commit") or "").lower()
                != context.target_commit
                or mutation_state.get("mutation_started") is not False
                or mutation_state.get("state") != "backup_pending"
            )
        ):
            return False
    except (KeyError, TypeError, ValueError, SchemaControlError):
        return False

    reconciled_at = naive_utc_now()
    result = db.execute(
        text(
            """
            UPDATE schema_migration_control
            SET state='completed',
                lease_expires_at=:reconciled_at,
                updated_at=:reconciled_at
            WHERE id='current'
              AND fencing_generation=:generation
              AND owner_attempt_id=:owner_attempt_id
              AND request_id=:request_id
              AND target_release=:target_release
              AND target_commit=:target_commit
              AND registry_fingerprint=:registry_fingerprint
              AND plan_fingerprint=:plan_fingerprint
              AND state='failed'
            """
        ),
        {
            "reconciled_at": reconciled_at,
            "generation": int(row["fencing_generation"]),
            "owner_attempt_id": context.admission_attempt_id,
            "request_id": context.request_id,
            "target_release": context.target_release,
            "target_commit": context.target_commit,
            "registry_fingerprint": context.registry_fingerprint,
            "plan_fingerprint": context.plan_fingerprint,
        },
    )
    if result.rowcount != 1:
        raise SchemaControlError(
            "schema_migration_control_false_failure_reconcile_fence_lost"
        )
    return True


def load_existing_update_context(
    db: Session,
    *,
    terminal_evidence: bool = False,
    allow_completed_rollover: bool = False,
) -> UpdateContext:
    request = read_regular_json(REQUEST_PATH)
    assert request is not None
    if terminal_evidence:
        validate_terminal_update_request(request)
    else:
        validate_update_request(request)
    request_id = request["request_id"]
    target_release, target_commit = target_identity(
        request,
        terminal_evidence=terminal_evidence,
    )
    row = db.execute(
        text(
            """
            SELECT *
            FROM schema_migration_control
            WHERE id='current'
            FOR UPDATE
            """
        )
    ).mappings().one_or_none()
    if row is None:
        raise SchemaControlError("schema_migration_control_row_missing")
    target_mismatch = (
        str(row["target_commit"]).lower() != target_commit
        or str(row["target_release"]) != target_release
        or int(row["target_schema_version"]) != TARGET_SCHEMA_VERSION
        or str(row["registry_fingerprint"]) != REGISTRY_FINGERPRINT
        or str(row["control_definition_fingerprint"])
        != CONTROL_DEFINITION_FINGERPRINT
    )
    if target_mismatch and allow_completed_rollover:
        state = str(row["state"])
        if (
            state == "failed"
            and _reconcile_known_false_legacy_gate_failure(db, row)
        ):
            state = "completed"
        if state != "completed":
            raise SchemaControlError(
                "schema_migration_control_rollover_requires_completed"
            )
        return load_prebootstrap_update_context(db)
    if target_mismatch:
        raise SchemaControlError("schema_migration_control_target_mismatch")
    expected_plan = plan_fingerprint(
        installed_version=str(row["installed_version"]),
        installed_commit=str(row["installed_commit"]).lower(),
        source_schema_version=int(row["source_schema_version"]),
        source_shape_fingerprint=str(row["source_shape_fingerprint"]),
        target_release=target_release,
        target_commit=target_commit,
    )
    if str(row["plan_fingerprint"]) != expected_plan:
        raise SchemaControlError("schema_migration_control_plan_mismatch")
    validate_retry_admission(
        request,
        request_id=request_id,
        target_release=target_release,
        target_commit=target_commit,
        plan_fingerprint_value=expected_plan,
    )
    return UpdateContext(
        request=request,
        request_id=request_id,
        admission_attempt_id=admission_attempt_id(request, request_id),
        target_release=target_release,
        target_commit=target_commit,
        installed_version=str(row["installed_version"]),
        installed_commit=str(row["installed_commit"]).lower(),
        source_schema_version=int(row["source_schema_version"]),
        source_shape_fingerprint=str(row["source_shape_fingerprint"]),
        registry_fingerprint=REGISTRY_FINGERPRINT,
        plan_fingerprint=expected_plan,
        **_update_context_identity_fields(
            request_id=request_id,
            installed_version=str(row["installed_version"]),
            installed_commit=str(row["installed_commit"]).lower(),
        ),
    )


def _control_tables_present(db: Session) -> tuple[bool, bool]:
    inspector = inspect(db.connection())
    return (
        inspector.has_table("schema_migration_control"),
        inspector.has_table("schema_migration_attempts"),
    )


def control_table_population(db: Session) -> tuple[int, int]:
    control_rows = db.execute(
        text("SELECT COUNT(*) FROM schema_migration_control")
    ).scalar_one()
    attempt_rows = db.execute(
        text("SELECT COUNT(*) FROM schema_migration_attempts")
    ).scalar_one()
    return int(control_rows), int(attempt_rows)


def verify_control_shape(db: Session) -> str:
    inspector = inspect(db.connection())
    expected_columns = {
        "schema_migration_control": {
            "id",
            "fencing_generation",
            "owner_attempt_id",
            "request_id",
            "installed_version",
            "installed_commit",
            "source_schema_version",
            "target_commit",
            "target_release",
            "target_schema_version",
            "registry_fingerprint",
            "plan_fingerprint",
            "source_shape_fingerprint",
            "control_definition_fingerprint",
            "state",
            "lease_expires_at",
            "updated_at",
        },
        "schema_migration_attempts": {
            "attempt_id",
            "admission_attempt_id",
            "request_id",
            "migration_id",
            "previous_version",
            "target_version",
            "status",
            "started_at",
            "completed_at",
            "fencing_generation",
            "installed_version",
            "installed_commit",
            "target_release",
            "target_commit",
            "registry_fingerprint",
            "plan_fingerprint",
            "definition_fingerprint",
            "before_shape_fingerprint",
            "after_shape_fingerprint",
            "failure_class",
            "failure_summary",
            "resumable",
            "details",
        },
    }
    expected_indexes = {
        "schema_migration_control": set(),
        "schema_migration_attempts": {
            "ix_schema_migration_attempt_request",
            "ix_schema_migration_attempt_status",
            "uq_schema_migration_attempt_applied_lineage",
        },
    }
    expected_checks = {
        "schema_migration_control": {
            "ck_schema_migration_control_fingerprints",
            "ck_schema_migration_control_state",
        },
        "schema_migration_attempts": {
            "ck_schema_migration_attempt_status",
            "ck_schema_migration_attempt_fingerprints",
        },
    }
    for table_name, columns in expected_columns.items():
        actual_columns = {
            str(column.get("name") or "")
            for column in inspector.get_columns(table_name)
        }
        if actual_columns != columns:
            raise SchemaControlError(f"{table_name}_column_shape_mismatch")
        indexes = {
            str(index.get("name") or "")
            for index in inspector.get_indexes(table_name)
        }
        if indexes != expected_indexes[table_name]:
            raise SchemaControlError(f"{table_name}_index_shape_mismatch")
        checks = {
            str(constraint.get("name") or "")
            for constraint in inspector.get_check_constraints(table_name)
        }
        if checks != expected_checks[table_name]:
            raise SchemaControlError(f"{table_name}_check_shape_mismatch")
        primary = inspector.get_pk_constraint(table_name)
        expected_primary = (
            ["id"]
            if table_name == "schema_migration_control"
            else ["attempt_id"]
        )
        if list(primary.get("constrained_columns") or []) != expected_primary:
            raise SchemaControlError(f"{table_name}_primary_key_mismatch")
    index_definition = db.execute(
        text(
            """
            SELECT indexdef
            FROM pg_indexes
            WHERE schemaname='public'
              AND tablename='schema_migration_attempts'
              AND indexname='uq_schema_migration_attempt_applied_lineage'
            """
        )
    ).scalar_one()
    normalized = _normalize_sql(index_definition).lower()
    if (
        "create unique index uq_schema_migration_attempt_applied_lineage"
        not in normalized
        or "schema_migration_attempts" not in normalized
        or "(migration_id, definition_fingerprint)" not in normalized
        or " where " not in normalized
        or "status" not in normalized
        or "'applied'" not in normalized
    ):
        raise SchemaControlError("schema_migration_attempt_unique_lineage_mismatch")
    return database_shape_fingerprint(
        db,
        exclude_tables=set(inspector.get_table_names())
        - {"schema_migration_control", "schema_migration_attempts"},
    )


def write_auth_snapshot(
    *,
    context: UpdateContext,
    actor_user_id: int,
    actor_subject: str,
    actor_role: str,
    generation: int,
    actor_generations: tuple[str, str | None] | None = None,
) -> None:
    now = datetime.now(timezone.utc)
    auth = {
            "schema_version": 1,
            "request_id": context.request_id,
            "target_version": context.target_release,
            "target_commit": context.target_commit,
            "target_schema_version": TARGET_SCHEMA_VERSION,
            "actor_subject": actor_subject,
            "actor_user_id": str(actor_user_id),
            "actor_role": actor_role,
            "permission": "manage_settings",
            "issued_at": now.isoformat().replace("+00:00", "Z"),
            "expires_at": (now + timedelta(hours=4))
            .isoformat()
            .replace("+00:00", "Z"),
            "fencing_generation": generation,
    }
    global_gen, account_gen = actor_generations or (
        user_session_generation(create=True), account_session_generation(actor_user_id)
    )
    # Keep the historical snapshot format. An older helper can still read it
    # during a slot switch; newer retry admission also verifies this binding.
    write_signed(AUTH_PATH.with_name("schema-auth-retry-authority.signed.json"), {
        "auth_sha256": hashlib.sha256(canonical_bytes(auth)).hexdigest(),
        "actor_usg": global_gen,
        "actor_asg": account_gen,
    })
    write_signed(AUTH_PATH, auth)


def _bootstrap_receipt_payload(
    *,
    context: UpdateContext,
    generation: int,
    state: str,
    control_shape_fingerprint: str | None,
    target_schema_version: int | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "request_id": context.request_id,
        "admission_attempt_id": context.admission_attempt_id,
        "target_release": context.target_release,
        "target_commit": context.target_commit,
        "target_schema_version": TARGET_SCHEMA_VERSION if target_schema_version is None else target_schema_version,
        "installed_version": context.installed_version,
        "installed_commit": context.installed_commit,
        "source_schema_version": context.source_schema_version,
        "source_shape_fingerprint": context.source_shape_fingerprint,
        "registry_fingerprint": context.registry_fingerprint,
        "plan_fingerprint": context.plan_fingerprint,
        "control_definition_fingerprint": CONTROL_DEFINITION_FINGERPRINT,
        "control_shape_fingerprint": control_shape_fingerprint,
        "fencing_generation": generation,
        "state": state,
        "updated_at": utc_now(),
    }


def _validate_historical_target_binding(release: str, commit: str, schema: int) -> None:
    if type(schema) is not int or not 1 <= schema <= TARGET_SCHEMA_VERSION:
        raise SchemaControlError("historical_target_schema_invalid")
    if schema != TARGET_SCHEMA_VERSION and (
        SOURCE_SCHEMA_VERSIONS.get(release) != schema
        or SOURCE_TAG_COMMITS.get(release) != str(commit).lower()
    ):
        raise SchemaControlError("historical_target_release_binding_invalid")


def _validate_bootstrap_receipt(
    payload: dict[str, Any],
    *,
    context: UpdateContext,
    expected_schema_version: int | None = None,
) -> None:
    expected = {
        "schema_version",
        "request_id",
        "admission_attempt_id",
        "target_release",
        "target_commit",
        "target_schema_version",
        "installed_version",
        "installed_commit",
        "source_schema_version",
        "source_shape_fingerprint",
        "registry_fingerprint",
        "plan_fingerprint",
        "control_definition_fingerprint",
        "control_shape_fingerprint",
        "fencing_generation",
        "state",
        "updated_at",
    }
    if (
        set(payload) != expected
        or type(payload.get("schema_version")) is not int
        or payload["schema_version"] != 1
    ):
        raise SchemaControlError("control_bootstrap_receipt_fields_invalid")
    for key, max_length in (
        ("request_id", 80),
        ("admission_attempt_id", 64),
        ("target_release", 80),
        ("target_commit", 40),
        ("installed_version", 80),
        ("installed_commit", 40),
        ("state", 20),
    ):
        exact_string(
            payload.get(key),
            code=f"control_bootstrap_receipt_{key}_invalid",
            max_length=max_length,
        )
    for key in (
        "target_schema_version",
        "source_schema_version",
        "fencing_generation",
    ):
        if type(payload.get(key)) is not int:
            raise SchemaControlError(
                f"control_bootstrap_receipt_{key}_invalid"
            )
    for key in (
        "source_shape_fingerprint",
        "registry_fingerprint",
        "plan_fingerprint",
        "control_definition_fingerprint",
    ):
        value = exact_string(
            payload.get(key),
            code=f"control_bootstrap_receipt_{key}_invalid",
            max_length=64,
        )
        if not re.fullmatch(r"[0-9a-f]{64}", value):
            raise SchemaControlError(
                f"control_bootstrap_receipt_{key}_invalid"
            )
    bindings = {
        "target_release": context.target_release,
        "target_commit": context.target_commit,
        "target_schema_version": TARGET_SCHEMA_VERSION if expected_schema_version is None else expected_schema_version,
        "installed_version": context.installed_version,
        "installed_commit": context.installed_commit,
        "source_schema_version": context.source_schema_version,
        "source_shape_fingerprint": context.source_shape_fingerprint,
        "registry_fingerprint": context.registry_fingerprint,
        "plan_fingerprint": context.plan_fingerprint,
        "control_definition_fingerprint": CONTROL_DEFINITION_FINGERPRINT,
    }
    for key, value in bindings.items():
        if payload.get(key) != value:
            raise SchemaControlError(
                f"control_bootstrap_receipt_{key}_mismatch"
            )
    if not REQUEST_RE.fullmatch(payload["request_id"]):
        raise SchemaControlError("control_bootstrap_receipt_request_invalid")
    if not ATTEMPT_RE.fullmatch(payload["admission_attempt_id"]):
        raise SchemaControlError(
            "control_bootstrap_receipt_attempt_invalid"
        )
    if payload.get("state") not in {"prepared", "adopted"}:
        raise SchemaControlError("control_bootstrap_receipt_state_invalid")
    if (
        type(payload.get("fencing_generation")) is not int
        or payload["fencing_generation"] <= 0
    ):
        raise SchemaControlError("control_bootstrap_receipt_fencing_invalid")
    control_shape = payload.get("control_shape_fingerprint")
    if payload["state"] == "prepared":
        if control_shape is not None:
            raise SchemaControlError(
                "control_bootstrap_receipt_control_shape_invalid"
            )
    elif (
        type(control_shape) is not str
        or not re.fullmatch(r"[0-9a-f]{64}", control_shape)
    ):
        raise SchemaControlError(
            "control_bootstrap_receipt_control_shape_invalid"
        )
    parse_utc(payload.get("updated_at"))


def start_attempt(
    db: Session,
    *,
    context: UpdateContext,
    generation: int,
    transition_id: str,
    previous_version: int | None,
    target_version: int,
    definition_fingerprint: str,
    before_shape_fingerprint: str,
) -> tuple[str, str]:
    return _schema_attempt_store().start_attempt(db, context=context, generation=generation, transition_id=transition_id, previous_version=previous_version, target_version=target_version, definition_fingerprint=definition_fingerprint, before_shape_fingerprint=before_shape_fingerprint)


def finish_attempt(
    db: Session,
    *,
    attempt_id: str,
    status: str,
    after_shape_fingerprint: str | None,
    details: dict[str, Any],
    failure_class: str | None = None,
    failure_summary: str | None = None,
    resumable: bool = False,
) -> None:
    return _schema_attempt_store().finish_attempt(db, attempt_id=attempt_id, status=status, after_shape_fingerprint=after_shape_fingerprint, details=details, failure_class=failure_class, failure_summary=failure_summary, resumable=resumable)


def bootstrap_or_resume_control(
    db: Session,
    *,
    context: UpdateContext,
    actor_user_id: int,
    actor_subject: str,
    actor_role: str,
    actor_generations: tuple[str, str | None] | None = None,
) -> int:
    has_control, has_attempts = _control_tables_present(db)
    if has_control != has_attempts:
        raise SchemaControlError("migration_control_partial_shape")
    precreated_empty_tables = False
    if has_control:
        control_rows, attempt_rows = control_table_population(db)
        if control_rows == 0:
            if attempt_rows != 0:
                raise SchemaControlError(
                    "migration_control_empty_state_inconsistent"
                )
            precreated_empty_tables = True
    if not has_control or precreated_empty_tables:
        existing_receipt = read_signed(
            CONTROL_BOOTSTRAP_RECEIPT_PATH,
            required=False,
        )
        if existing_receipt is not None:
            raise SchemaControlError(
                "control_bootstrap_receipt_without_state"
            )
        generation = 1
        write_auth_snapshot(
            context=context,
            actor_user_id=actor_user_id,
            actor_subject=actor_subject,
            actor_role=actor_role,
            generation=generation,
            actor_generations=actor_generations,
        )
        write_signed(
            CONTROL_BOOTSTRAP_RECEIPT_PATH,
            _bootstrap_receipt_payload(
                context=context,
                generation=generation,
                state="prepared",
                control_shape_fingerprint=None,
            ),
        )
        if not has_control:
            db.execute(text(CONTROL_DDL))
        control_shape = verify_control_shape(db)
        now = naive_utc_now()
        db.execute(
            text(
                """
                INSERT INTO schema_migration_control (
                    id, fencing_generation, owner_attempt_id, request_id,
                    installed_version, installed_commit,
                    source_schema_version, target_commit, target_release,
                    target_schema_version, registry_fingerprint,
                    plan_fingerprint, source_shape_fingerprint,
                    control_definition_fingerprint, state,
                    lease_expires_at, updated_at
                ) VALUES (
                    'current', :generation, :owner_attempt_id, :request_id,
                    :installed_version, :installed_commit,
                    :source_schema_version, :target_commit, :target_release,
                    :target_schema_version, :registry_fingerprint,
                    :plan_fingerprint, :source_shape_fingerprint,
                    :control_definition_fingerprint, 'prepared',
                    :lease_expires_at, :updated_at
                )
                """
            ),
            {
                "generation": generation,
                "owner_attempt_id": context.admission_attempt_id,
                "request_id": context.request_id,
                "installed_version": context.installed_version,
                "installed_commit": context.installed_commit,
                "source_schema_version": context.source_schema_version,
                "target_commit": context.target_commit,
                "target_release": context.target_release,
                "target_schema_version": TARGET_SCHEMA_VERSION,
                "registry_fingerprint": context.registry_fingerprint,
                "plan_fingerprint": context.plan_fingerprint,
                "source_shape_fingerprint": context.source_shape_fingerprint,
                "control_definition_fingerprint": (
                    CONTROL_DEFINITION_FINGERPRINT
                ),
                "lease_expires_at": now + timedelta(minutes=15),
                "updated_at": now,
            },
        )
        attempt_id, attempt_status = start_attempt(
            db,
            context=context,
            generation=generation,
            transition_id=CONTROL_BOOTSTRAP_MIGRATION_ID,
            previous_version=context.source_schema_version,
            target_version=context.source_schema_version,
            definition_fingerprint=CONTROL_DEFINITION_FINGERPRINT,
            before_shape_fingerprint=context.source_shape_fingerprint,
        )
        if attempt_status != "started":
            raise SchemaControlError("control_bootstrap_attempt_preexisting")
        finish_attempt(
            db,
            attempt_id=attempt_id,
            status="applied",
            after_shape_fingerprint=control_shape,
            details={"control_shape_verified": True},
        )
        db.commit()
        write_signed(
            CONTROL_BOOTSTRAP_RECEIPT_PATH,
            _bootstrap_receipt_payload(
                context=context,
                generation=generation,
                state="adopted",
                control_shape_fingerprint=control_shape,
            ),
        )
        return generation

    row = db.execute(
        text(
            "SELECT * FROM schema_migration_control "
            "WHERE id='current' FOR UPDATE"
        )
    ).mappings().one()
    receipt = read_signed(CONTROL_BOOTSTRAP_RECEIPT_PATH)
    assert receipt is not None
    (
        receipt_context,
        control_shape,
    ) = _validate_persistent_bootstrap_evidence(
        db,
        receipt,
        current_generation=int(row["fencing_generation"]),
        allow_prepared=True,
    )
    if receipt.get("state") == "prepared":
        write_signed(
            CONTROL_BOOTSTRAP_RECEIPT_PATH,
            _bootstrap_receipt_payload(
                context=receipt_context,
                generation=int(receipt["fencing_generation"]),
                state="adopted",
                control_shape_fingerprint=control_shape,
                target_schema_version=int(receipt["target_schema_version"]),
            ),
        )

    same_admission = (
        str(row["owner_attempt_id"]) == context.admission_attempt_id
        and str(row["request_id"]) == context.request_id
    )
    if same_admission:
        generation = int(row["fencing_generation"])
    else:
        prior_state = str(row["state"])
        if prior_state == "completed":
            if context.source_schema_version == TARGET_SCHEMA_VERSION:
                validate_exact_target_noop(db)
            else:
                validate_initial_context_database(db, context=context)
                validate_exact_target_noop(db, expected_schema_version=context.source_schema_version)
        elif prior_state == "failed":
            if (
                context.request.get("retry_of_request_id")
                != str(row["request_id"])
                or not context.request.get("migration_attempt_id")
            ):
                raise SchemaControlError(
                    "migration_control_failed_rollover_forbidden"
                )
        else:
            raise SchemaControlError(
                "migration_control_active_rollover_forbidden"
            )
        generation = int(row["fencing_generation"]) + 1
        updated = db.execute(
            text(
                """
                UPDATE schema_migration_control
                SET fencing_generation=:generation,
                    owner_attempt_id=:owner_attempt_id,
                    request_id=:request_id,
                    installed_version=:installed_version,
                    installed_commit=:installed_commit,
                    source_schema_version=:source_schema_version,
                    target_commit=:target_commit,
                    target_release=:target_release,
                    target_schema_version=:target_schema_version,
                    registry_fingerprint=:registry_fingerprint,
                    plan_fingerprint=:plan_fingerprint,
                    source_shape_fingerprint=:source_shape_fingerprint,
                    control_definition_fingerprint=:control_definition_fingerprint,
                    state='prepared',
                    lease_expires_at=:lease_expires_at,
                    updated_at=:updated_at
                WHERE id='current'
                  AND fencing_generation=:prior_generation
                  AND owner_attempt_id=:prior_owner_attempt_id
                  AND request_id=:prior_request_id
                  AND state=:prior_state
                """
            ),
            {
                "generation": generation,
                "owner_attempt_id": context.admission_attempt_id,
                "request_id": context.request_id,
                "installed_version": context.installed_version,
                "installed_commit": context.installed_commit,
                "source_schema_version": context.source_schema_version,
                "target_commit": context.target_commit,
                "target_release": context.target_release,
                "target_schema_version": TARGET_SCHEMA_VERSION,
                "registry_fingerprint": context.registry_fingerprint,
                "plan_fingerprint": context.plan_fingerprint,
                "source_shape_fingerprint": (
                    context.source_shape_fingerprint
                ),
                "control_definition_fingerprint": (
                    CONTROL_DEFINITION_FINGERPRINT
                ),
                "lease_expires_at": naive_utc_now()
                + timedelta(minutes=15),
                "updated_at": naive_utc_now(),
                "prior_generation": int(row["fencing_generation"]),
                "prior_owner_attempt_id": str(row["owner_attempt_id"]),
                "prior_request_id": str(row["request_id"]),
                "prior_state": prior_state,
            },
        )
        if updated.rowcount != 1:
            raise SchemaControlError(
                "migration_control_rollover_fence_lost"
            )
        db.commit()
    write_auth_snapshot(
        context=context,
        actor_user_id=actor_user_id,
        actor_subject=actor_subject,
        actor_role=actor_role,
        generation=generation,
        actor_generations=actor_generations,
    )
    return generation


def update_control_state(
    db: Session,
    *,
    context: UpdateContext,
    generation: int,
    state: str,
) -> None:
    return _schema_attempt_store().update_control_state(db, context=context, generation=generation, state=state)


def validate_stage_receipt_payload(
    payload: dict[str, Any],
    *,
    context: UpdateContext,
    generation: int,
    expected_state: str | None = None,
) -> dict[str, Any]:
    return _schema_stage_receipts().validate_stage_receipt_payload(payload, context=context, generation=generation, expected_state=expected_state)


def write_stage_receipt(
    path: Path,
    *,
    context: UpdateContext,
    generation: int,
    transition_attempt_id_value: str,
    state: str,
    retryable: bool,
    error_code: str,
    summary: str,
    operator_action: str,
    details: dict[str, Any] | None = None,
) -> None:
    return _schema_stage_receipts().write_stage_receipt(path, context=context, generation=generation, transition_attempt_id_value=transition_attempt_id_value, state=state, retryable=retryable, error_code=error_code, summary=summary, operator_action=operator_action, details=details)


def acquire_schema_lock(db: Session) -> int:
    backend_pid = db.execute(text("SELECT pg_backend_pid()")).scalar_one()
    if type(backend_pid) is not int or backend_pid <= 0:
        raise SchemaControlError("schema_pipeline_backend_pid_invalid")
    db.execute(text("SELECT pg_advisory_lock(660128)"))
    return backend_pid


def release_schema_lock(db: Session) -> None:
    try:
        db.execute(text("SELECT pg_advisory_unlock(660128)"))
        db.commit()
    except Exception:
        db.rollback()


def target_shape_is_exact(db: Session) -> tuple[bool, str]:
    return _schema_transition_compatibility().target_shape_is_exact(db)


def classify_retry(
    reason: str,
    evidence: Mapping[str, Any],
) -> RetryClassification:
    expected = {
        "schema_version",
        "mutation_started",
        "physical_mutation_possible",
        "transaction_rolled_back",
        "rollback_verified",
        "schema_shape_unchanged",
        "history_unchanged",
        "canonical_transition_committed",
        "foreign_state_detected",
    }
    exact_types = (
        set(evidence) == expected
        and type(evidence.get("schema_version")) is int
        and evidence["schema_version"] == 1
        and all(
            type(evidence.get(key)) is bool
            for key in expected - {"schema_version"}
        )
    )
    retryable = bool(
        type(reason) is str
        and reason in SAFE_RETRY_REASONS
        and exact_types
        and not evidence["physical_mutation_possible"]
        and evidence["transaction_rolled_back"]
        and evidence["rollback_verified"]
        and evidence["schema_shape_unchanged"]
        and evidence["history_unchanged"]
        and not evidence["canonical_transition_committed"]
        and not evidence["foreign_state_detected"]
    )
    return RetryClassification(
        retryable=retryable,
        public_state="failed" if retryable else "recovery_required",
    )
