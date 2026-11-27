#!/usr/bin/env python3
from __future__ import annotations

import argparse
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence


def _exec_module_without_bytecode(spec: Any, module: Any) -> None:
    """Load runtime authority code without mutating its source directory."""

    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous


def _load_bridge_components():
    # Resolve beside this exact source, even when loaded by a different slot's
    # bootstrap. Ambient sys.path must not mix implementations across releases.
    directory = Path(__file__).resolve().parent / "km_vms_bridge"
    name = "_kmvms_bridge_" + hashlib.sha256(str(directory).encode()).hexdigest()[:24]
    spec = importlib.util.spec_from_file_location(
        name, directory / "__init__.py", submodule_search_locations=[str(directory)],
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("bridge_components_unavailable")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    _exec_module_without_bytecode(spec, module)
    return module


_bridge_components = _load_bridge_components()
release_images = _bridge_components.release_images
MAX_CONTROL_BYTES = _bridge_components.MAX_CONTROL_BYTES
MAX_LEGACY_ADMISSION_BYTES = _bridge_components.MAX_LEGACY_ADMISSION_BYTES
MAX_LEGACY_ADMISSION_ENTRIES = _bridge_components.MAX_LEGACY_ADMISSION_ENTRIES
DEFAULT_TIMEOUT_SECONDS = _bridge_components.DEFAULT_TIMEOUT_SECONDS
MIN_TIMEOUT_SECONDS = _bridge_components.MIN_TIMEOUT_SECONDS
MAX_TIMEOUT_SECONDS = _bridge_components.MAX_TIMEOUT_SECONDS
DEFAULT_POLL_SECONDS = _bridge_components.DEFAULT_POLL_SECONDS
PERMISSION_GATE_TIMEOUT_SECONDS = _bridge_components.PERMISSION_GATE_TIMEOUT_SECONDS
REQUEST_ID_RE = _bridge_components.REQUEST_ID_RE
PROJECT_NAME_RE = _bridge_components.PROJECT_NAME_RE
HELPER_IMAGE_RE = _bridge_components.HELPER_IMAGE_RE
IMAGE_ID_RE = _bridge_components.IMAGE_ID_RE
CONTAINER_ID_RE = _bridge_components.CONTAINER_ID_RE
COMMIT_SHA_RE = _bridge_components.COMMIT_SHA_RE
SLOT_ID_RE = _bridge_components.SLOT_ID_RE
ARCHIVE_RUNTIME_TARGET_RE = _bridge_components.ARCHIVE_RUNTIME_TARGET_RE
SUBMISSION_ID_RE = _bridge_components.SUBMISSION_ID_RE
LEGACY_REQUIRED_IMAGE_SERVICES = _bridge_components.LEGACY_REQUIRED_IMAGE_SERVICES
OPTIONAL_PERSISTENT_IMAGE_SERVICES = _bridge_components.OPTIONAL_PERSISTENT_IMAGE_SERVICES
TARGET_BUILD_SERVICES = _bridge_components.TARGET_BUILD_SERVICES
TARGET_EVIDENCE_SERVICES = _bridge_components.TARGET_EVIDENCE_SERVICES
ACTIVATION_RUNTIME_SERVICES = _bridge_components.ACTIVATION_RUNTIME_SERVICES
CORE_RUNTIME_SERVICES = _bridge_components.CORE_RUNTIME_SERVICES
REQUEST_SCOPED_COMPOSE_EVIDENCE_FIELDS = _bridge_components.REQUEST_SCOPED_COMPOSE_EVIDENCE_FIELDS
REQUEST_ID_COMPOSE_TOKEN = _bridge_components.REQUEST_ID_COMPOSE_TOKEN
LEGACY_HISTORICAL_REQUEST_FIELDS = _bridge_components.LEGACY_HISTORICAL_REQUEST_FIELDS
LEGACY_SNAPSHOT_REQUEST_FIELDS = _bridge_components.LEGACY_SNAPSHOT_REQUEST_FIELDS
SCHEMA_RETRY_REQUEST_FIELDS = _bridge_components.SCHEMA_RETRY_REQUEST_FIELDS
CURRENT_SINGLE_REQUEST_FIELDS = _bridge_components.CURRENT_SINGLE_REQUEST_FIELDS
NORMALIZED_REQUEST_FIELDS = _bridge_components.NORMALIZED_REQUEST_FIELDS
UPDATE_LINEAGE_FILENAME = _bridge_components.UPDATE_LINEAGE_FILENAME
UPDATE_LINEAGE_MAX_BYTES = _bridge_components.UPDATE_LINEAGE_MAX_BYTES
CURRENT_PRODUCT_DB_SCHEMA_VERSION = _bridge_components.CURRENT_PRODUCT_DB_SCHEMA_VERSION
ACTIVE_STATUSES = _bridge_components.ACTIVE_STATUSES
TERMINAL_STATUSES = _bridge_components.TERMINAL_STATUSES
INACTIVE_STATUSES = _bridge_components.INACTIVE_STATUSES
KNOWN_STATUSES = _bridge_components.KNOWN_STATUSES
RECEIPT_STATUSES = _bridge_components.RECEIPT_STATUSES
UNBOUND_STATUS_ALLOWED = _bridge_components.UNBOUND_STATUS_ALLOWED
BridgeError = _bridge_components.BridgeError
utcnow = _bridge_components.utcnow
read_json_object = _bridge_components.read_json_object
atomic_write_json = _bridge_components.atomic_write_json
read_regular_text = _bridge_components.read_regular_text
atomic_write_text = _bridge_components.atomic_write_text
write_receipt = _bridge_components.write_receipt
extract_active_request = _bridge_components.extract_active_request
read_status = _bridge_components.read_status
validate_completed_status = _bridge_components.validate_completed_status
require_request_id = _bridge_components.require_request_id
require_project_name = _bridge_components.require_project_name
require_helper_image = _bridge_components.require_helper_image
require_image_id = _bridge_components.require_image_id
require_timeout = _bridge_components.require_timeout
require_app_dir = _bridge_components.require_app_dir
validate_receipt_binding = _bridge_components.validate_receipt_binding
BridgeHandoffExecutor = _bridge_components.BridgeHandoffExecutor







def inventory_bound_source_token(slot_id: str, inventory_sha256: str) -> str:
    """Return a non-official 40-hex compatibility token for schema records."""

    if not re.fullmatch(r"initial-[0-9a-f]{64}", str(slot_id or "")):
        raise BridgeError(
            "inventory_bound_identity_invalid",
            "Inventory-bound initial slot identity is invalid.",
        )
    if not re.fullmatch(r"[0-9a-f]{64}", str(inventory_sha256 or "")):
        raise BridgeError(
            "inventory_bound_identity_invalid",
            "Inventory-bound source inventory identity is invalid.",
        )
    return hashlib.sha256(
        (
            "km-vms-inventory-bound-source-v1\0"
            f"{slot_id}\0{inventory_sha256}"
        ).encode("ascii")
    ).hexdigest()[:40]




def load_update_lineage() -> dict[str, Any]:
    configured = str(os.getenv("KMVMS_UPDATE_LINEAGE_FILE") or "").strip()
    candidates = (
        [Path(configured)]
        if configured
        else [
            parent / "release" / UPDATE_LINEAGE_FILENAME
            for parent in (*Path(__file__).resolve().parents, Path.cwd())
        ]
    )
    path = next((candidate for candidate in candidates if candidate.is_file()), None)
    if path is None:
        raise RuntimeError("update_lineage_file_missing")
    info = path.lstat()
    if (
        path.is_symlink()
        or not path.is_file()
        or info.st_size <= 1
        or info.st_size > UPDATE_LINEAGE_MAX_BYTES
    ):
        raise RuntimeError("update_lineage_file_invalid")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise RuntimeError("update_lineage_json_invalid") from exc
    required = {
        "schema_version",
        "product",
        "tag_commits",
        "schema_versions",
        "shape_fingerprints",
        "shape_alternates",
    }
    tag_commits = payload.get("tag_commits") if type(payload) is dict else None
    schema_versions = payload.get("schema_versions") if type(payload) is dict else None
    shape_fingerprints = (
        payload.get("shape_fingerprints") if type(payload) is dict else None
    )
    shape_alternates = (
        payload.get("shape_alternates") if type(payload) is dict else None
    )
    if (
        type(payload) is not dict
        or set(payload) != required
        or type(payload.get("schema_version")) is not int
        or payload["schema_version"] != 1
        or payload.get("product") != "KM VMS"
        or type(tag_commits) is not dict
        or type(schema_versions) is not dict
        or type(shape_fingerprints) is not dict
        or type(shape_alternates) is not dict
        or not tag_commits
        or len(tag_commits) > 256
        or set(tag_commits) != set(schema_versions)
        or set(tag_commits) != set(shape_fingerprints)
        or not set(shape_alternates).issubset(tag_commits)
    ):
        raise RuntimeError("update_lineage_contract_invalid")
    versions = list(tag_commits)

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
            or not COMMIT_SHA_RE.fullmatch(commit)
            or commit != commit.lower()
            or type(schema_version) is not int
            or schema_version < 1
            or schema_version > CURRENT_PRODUCT_DB_SCHEMA_VERSION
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


UPDATE_LINEAGE = load_update_lineage()
SOURCE_TAG_COMMITS: dict[str, str] = dict(UPDATE_LINEAGE["tag_commits"])















def load_archive_policy():
    script = Path(__file__).with_name("km-vms-archive-policy.py")
    if script.is_symlink() or not script.is_file():
        raise BridgeError("archive_roots_manifest_invalid", "Trusted archive policy is unavailable.")
    spec = importlib.util.spec_from_file_location("km_vms_archive_policy", script)
    if spec is None or spec.loader is None:
        raise BridgeError("archive_roots_manifest_invalid", "Trusted archive policy cannot be loaded.")
    module = importlib.util.module_from_spec(spec)
    _exec_module_without_bytecode(spec, module)
    return module


def protected_archive_override(app_dir: Path, project_name: str | None = None) -> Path | None:
    try:
        return load_archive_policy().materialize(app_dir, project_name or resolve_stable_project_name(app_dir))
    except Exception as exc:
        if getattr(exc, "code", None) == "archive_probe_image_unavailable":
            raise BridgeError("archive_probe_image_unavailable", "Required archive validation image is unavailable.") from exc
        raise BridgeError("archive_roots_manifest_invalid", "Archive bindings could not be validated safely.") from exc


def normalize_archive_roots_override(app_dir: Path) -> bool:
    # API-writable YAML is a compatibility projection, never executable input.
    protected_archive_override(app_dir)
    return False


def _archive_service_observation(project: str, service: str) -> dict | None:
    filters = ["--filter", f"label=com.docker.compose.project={project}",
               "--filter", f"label=com.docker.compose.service={service}"]
    ids = run_command(["docker", "ps", "-aq", *filters], timeout=15,
                      error_code="archive_recovery_not_ready",
                      error_message="Archive service observation is unavailable.").stdout.splitlines()
    if not ids:
        return None  # Respect an intentionally removed deployment.
    if len(ids) != 1 or not re.fullmatch(r"[0-9a-f]{12,64}", ids[0]):
        raise BridgeError("archive_recovery_not_ready", "Archive runtime is not uniquely identified.")
    # Filter by name again inside inspect. Only emit the few non-sensitive
    # fields used by this recovery; never fetch full container environment.
    template = (
        '{{index .Config.Labels "com.docker.compose.project"}}\n'
        '{{index .Config.Labels "com.docker.compose.service"}}\n'
        '{{json .State}}\n{{json .Mounts}}\n'
        '{{json .HostConfig.RestartPolicy.Name}}\n'
        '{{range .Config.Env}}{{if eq (printf "%.29s" .) "KMVMS_OFFLINE_ARCHIVE_MOUNTS="}}{{println .}}{{end}}{{end}}'
    )
    observed = run_command(["docker", "inspect", "--format", template, ids[0]], timeout=15,
                           error_code="archive_recovery_not_ready",
                           error_message="Archive service observation is unavailable.").stdout.splitlines()
    if len(observed) < 5 or observed[:2] != [project, service]:
        raise BridgeError("archive_recovery_not_ready", "Archive runtime identity does not match the installation.")
    state, mounts = json.loads(observed[2]), json.loads(observed[3])
    offline = set()
    for value in observed[5:]:
        if value.startswith("KMVMS_OFFLINE_ARCHIVE_MOUNTS="):
            snapshot = json.loads(value.split("=", 1)[1])
            if type(snapshot) is list and all(type(item) is str for item in snapshot):
                offline.update(snapshot)
    return {
        "state": state,
        "restart_policy": json.loads(observed[4]),
        "offline": offline,
        "mounts": {row["Destination"]: (row["Source"], not row["RW"])
                   for row in mounts if row.get("Type") == "bind"},
    }


def archive_recovery_changes(evidence, observations, sentinel, *, unavailable_primary=False):
    """Only take action for a lost mount or one deliberately omitted on startup."""
    drop, attach = set(), set()
    for item in evidence:
        target = item["target"]
        state = (item["source"], False) if item["available"] else (
            (sentinel, True) if target == "/storage/archive" else None
        )
        for observation in observations:
            if observation["mounts"].get(target) == state:
                continue
            if not item["available"] and target not in observation["offline"]:
                drop.add(target)
            elif item["available"] and (target in observation["offline"] or (
                target == "/storage/archive" and unavailable_primary
            )):
                attach.add(target)
    return drop, attach


def reconcile_archive_mounts(app_dir, project_name, *, returning, now, boot_recovery):
    """One bounded pass from the existing update helper, on the active slot only."""
    bootstrap = load_stable_bootstrap(app_dir)
    if bootstrap.writer_isolation_active(app_dir):
        return True, None
    bundle, _ = bootstrap.validate_current_bundle(app_dir)
    engine = bootstrap.load_slot_engine(bundle)
    slot_id, source, manifest = bootstrap.resolve_authority(app_dir, project_name=project_name, repair=False)
    # /host-app and the exact installed host path are separate bind aliases
    # of this same slot inside the helper container.
    if not source.samefile(Path(__file__).resolve().parents[1]):
        return False, None  # Keep a helper process from a previous slot inert.
    config = manifest["compose_evidence"]["services"]
    if not {"api", "recorder", "postgres"}.issubset(config):
        return False, None
    entries = [_archive_service_observation(project_name, name) for name in ("api", "recorder")]
    if any(entry is None for entry in entries):
        return False, None
    policy = load_archive_policy()
    override = policy.materialize(app_dir, project_name)
    if override is None:
        return False, None
    evidence = policy.mount_evidence(app_dir)
    missing = any(not item["available"] for item in evidence)
    host_app, _ = policy.installer_paths(app_dir)
    sentinel = str(Path(host_app) / policy.AUTHORITY_DIRECTORY / policy.OFFLINE_PRIMARY)
    drop, attach = archive_recovery_changes(
        evidence, entries, sentinel,
        unavailable_primary=any(entry["mounts"].get("/storage/archive") == (sentinel, True) for entry in entries),
    )
    if not drop and not attach:
        return missing, None
    # Docker can reject a bind before persisting State.Error. Only during
    # helper startup, and only to drop an actually missing old bind, recover
    # stopped services configured to autostart. Honor maintenance isolation
    # and do not revive an intentionally stopped app on a later reattachment.
    if any(entry["state"].get("Paused") or entry["state"].get("Status") == "removing" for entry in entries):
        return missing, None
    active_or_failed = any(entry["state"].get("Running") or entry["state"].get("Error") for entry in entries)
    cold_bind_failure = (boot_recovery and drop
                         and all(entry["restart_policy"] == "always" for entry in entries))
    if not (active_or_failed or cold_bind_failure):
        return missing, None
    if attach and not drop:
        signature = tuple((item["target"], item["identity"]["volume"], item["identity"]["inode"])
                          for item in evidence if item["target"] in attach and item["identity"])
        if returning is None or returning[0] != signature:
            return True, (signature, now)
        if now - returning[1] < 30:
            return True, returning
    database = _archive_service_observation(project_name, "postgres")
    if not database or (database["state"].get("Health") or {}).get("Status") != "healthy":
        return True, returning
    with tempfile.TemporaryDirectory(prefix="km-vms-archive-recovery-") as temporary:
        compose, env, _, _ = slot_compose(app_dir, project_name, slot_id, engine=engine,
                                          override_root=Path(temporary), with_image_override=True)
        if policy.mount_evidence(app_dir) != evidence or bootstrap.writer_isolation_active(app_dir):
            return True, None  # Never apply an old observation after a change.
        run_command([*compose, "up", "-d", "--no-build", "--no-deps", "api", "recorder"],
                    env=env, timeout=160, error_code="archive_recovery_start_failed",
                    error_message="Archive runtime did not converge.")
        wait_compose_service_ready(compose, "api", env=env, timeout_seconds=45)
    return missing, None




def capture_installed_source_identity(
    app_dir: Path,
    *,
    request_id: str,
    target_source_dir: Path | None = None,
    installed_source_dir: Path | None = None,
    request_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    control_dir = app_dir / "data/update-control"
    installed_root = installed_source_dir or app_dir
    source_identity = read_json_object(
        installed_root / ".km-vms-source.json"
    )
    installed_release_identity = read_json_object(
        installed_root / ".km-vms-release.json",
        missing_ok=True,
    )
    release_root = target_source_dir or app_dir
    release_identity = read_json_object(
        release_root / "release/km-vms-release.json"
    )
    assert source_identity is not None
    assert release_identity is not None
    if request_override is None:
        authority = read_json_object(
            control_dir / "update-request.json",
            max_bytes=MAX_LEGACY_ADMISSION_BYTES,
        )
        assert authority is not None
        request = extract_active_request(
            authority,
            request_id=request_id,
        )
    else:
        source_override = request_override.get("source")
        if (
            set(request_override)
            != {
                "schema_version",
                "request_id",
                "requested_at",
                "intent",
                "confirmed",
                "source",
            }
            or request_override.get("schema_version") != 1
            or request_override.get("request_id") != request_id
            or request_override.get("intent") != "apply_update"
            or request_override.get("confirmed") is not True
            or type(request_override.get("requested_at")) is not str
            or not request_override["requested_at"]
            or type(source_override) is not dict
            or set(source_override) != {"version", "commit"}
            or type(source_override.get("version")) is not str
            or not source_override["version"]
            or type(source_override.get("commit")) is not str
            or not COMMIT_SHA_RE.fullmatch(source_override["commit"])
        ):
            raise BridgeError(
                "terminal_request_invalid",
                "Terminal update activation request is invalid.",
            )
        request = json.loads(json.dumps(request_override))
    source = request.get("source")
    target_commit = (
        str(source.get("commit") or "").lower()
        if isinstance(source, dict)
        else ""
    )
    requested_target_version = (
        str(source.get("version") or "")
        if isinstance(source, dict)
        else ""
    )
    target_repo = (
        str(source.get("repo") or "").lower()
        if isinstance(source, dict)
        and request_override is None
        else ""
    )
    if request_override is not None:
        target_repo = "kmishnev87/framebastion-km-vms"
    release_commit_value = release_identity.get("commit_sha")
    release_commit = (
        str(release_commit_value).lower()
        if isinstance(release_commit_value, str)
        else None
    )
    release_version = str(release_identity.get("version") or "")
    installed_commit = str(source_identity.get("commit_sha") or "").lower()
    installed_repo = str(source_identity.get("github_repo") or "")
    # Admit only the exact published legacy release, in the terminal handoff
    # of the channel-transfer release. Never change the installed provenance
    # or use the former repository as a target/download origin.
    legacy_channel_transfer = (
        request_override is not None
        and installed_source_dir is not None
        and release_version == "1.0.18"
        and installed_repo.lower() == "kmishnev87/km-vms"
        and source_identity.get("source_kind") == "github-tarball"
        and source_identity.get("ref") == "v1.0.14"
        and installed_commit == "31863991e4fecd3ebc82cf1c1a1e6556ff755ebf"
        and SOURCE_TAG_COMMITS.get("1.0.14") == installed_commit
    )
    initial_identity = bool(
        isinstance(installed_release_identity, dict)
        and
        installed_release_identity.get("identity_mode") == "inventory_bound"
        and installed_release_identity.get("slot_kind")
        == "initial_install_snapshot"
        and installed_release_identity.get("commit_sha") is None
        and re.fullmatch(
            r"initial-[0-9a-f]{64}",
            str(installed_release_identity.get("slot_id") or ""),
        )
    )
    initial_projection: dict[str, Any] | None = None
    if initial_identity:
        try:
            installed_engine = load_slot_engine(installed_root)
            initial_projection = installed_engine.validate_installed_slot_projection(
                app_dir
            )
        except Exception as exc:
            raise BridgeError(
                getattr(exc, "code", "installed_projection_invalid"),
                "Inventory-bound installed-slot evidence is invalid.",
            ) from exc
    if (
        type(request.get("schema_version")) is not int
        or request.get("schema_version") not in {1, 2}
        or request.get("request_id") != request_id
        or request.get("intent") != "apply_update"
        or request.get("confirmed") is not True
        or not COMMIT_SHA_RE.fullmatch(target_commit)
        or target_repo != "kmishnev87/framebastion-km-vms"
        or not release_version
        or (
            requested_target_version
            and requested_target_version != release_version
        )
        or type(release_identity.get("schema_version")) is not int
        or release_identity["schema_version"] != 1
        or release_identity.get("product") != "KM VMS"
        or release_identity.get("tag") != f"v{release_version}"
        or release_identity.get("source_kind") != "github-release"
        or str(release_identity.get("source_repo") or "").lower()
        != target_repo
        or release_identity.get("source_ref") != f"v{release_version}"
        or release_identity.get("evidence_model")
        != "semver_tag_resolves_to_commit"
        or "commit_sha" not in release_identity
        or (
            release_commit is not None
            and (
                not COMMIT_SHA_RE.fullmatch(release_commit)
                or release_commit != target_commit
            )
        )
        or type(source_identity.get("schema_version")) is not int
        or source_identity["schema_version"] != 1
        or (
            not initial_identity
            and (
                (
                    installed_repo.lower() != "kmishnev87/framebastion-km-vms"
                    and not legacy_channel_transfer
                )
                or not COMMIT_SHA_RE.fullmatch(installed_commit)
            )
        )
        or (
            initial_identity
            and (
                initial_projection is None
                or initial_projection.get("slot_id")
                != installed_release_identity.get("slot_id")
                or initial_projection.get("version")
                != installed_release_identity.get("version")
            )
        )
    ):
        raise BridgeError(
            "source_handoff_invalid",
            "Installed and target source identities cannot be bound safely.",
        )
    initial_inventory_sha256: str | None = None
    if initial_identity:
        installed_version = str(installed_release_identity.get("version") or "")
        initial_inventory_sha256 = str(
            (initial_projection or {}).get("inventory_sha256") or ""
        ).lower()
        installed_commit_value = inventory_bound_source_token(
            str(installed_release_identity.get("slot_id") or ""),
            initial_inventory_sha256,
        )
    else:
        installed_version = next(
            (
                version
                for version, commit in SOURCE_TAG_COMMITS.items()
                if commit == installed_commit
            ),
            None,
        )
        if installed_version is None and installed_commit == target_commit:
            installed_version = release_version
        installed_commit_value = installed_commit
    if installed_version is None:
        raise BridgeError(
            "installed_source_unsupported",
            "Installed source commit is outside the supported update lineage.",
        )
    if request_id.lower().startswith("stage609-") != (
        installed_version in {"0.7.2", "0.7.3"}
    ):
        raise BridgeError(
            "source_request_family_mismatch",
            "Installed source and legacy request families do not match.",
        )
    identity = {
        "schema_version": 1,
        "request_id": request_id.lower(),
        "installed_version": installed_version,
        "installed_commit": installed_commit_value,
        "identity_mode": (
            "inventory_bound" if initial_identity else "trusted_release"
        ),
        "slot_id": (
            installed_release_identity.get("slot_id")
            if initial_identity
            else None
        ),
        "inventory_sha256": initial_inventory_sha256,
        "recorded_at": utcnow(),
    }
    identity_path = control_dir / "pre-overlay-source-identity.json"
    existing = read_json_object(identity_path, missing_ok=True)
    if existing is not None and existing.get("request_id") == request_id.lower():
        existing_fields = {
            "schema_version",
            "request_id",
            "installed_version",
            "installed_commit",
            "identity_mode",
            "slot_id",
            "inventory_sha256",
            "recorded_at",
        }
        existing_version = str(existing.get("installed_version") or "")
        existing_commit = (
            str(existing.get("installed_commit") or "").lower()
            if existing.get("installed_commit") is not None
            else None
        )
        lineage_commit = SOURCE_TAG_COMMITS.get(existing_version)
        existing_lineage_valid = (
            lineage_commit == existing_commit
            if lineage_commit is not None
            else (
                existing_version == release_version
                and existing_commit == target_commit
            )
        )
        if existing.get("identity_mode") == "inventory_bound":
            existing_inventory = str(
                existing.get("inventory_sha256") or ""
            ).lower()
            existing_slot = str(existing.get("slot_id") or "")
            existing_lineage_valid = bool(
                isinstance(existing_commit, str)
                and existing_commit
                == inventory_bound_source_token(
                    existing_slot,
                    existing_inventory,
                )
                and existing_slot
                == str(installed_release_identity.get("slot_id") or "")
                and existing_inventory == initial_inventory_sha256
                and existing_version
            )
        existing_family_valid = (
            request_id.lower().startswith("stage609-")
            == (existing_version in {"0.7.2", "0.7.3"})
        )
        if (
            set(existing) != existing_fields
            or existing.get("schema_version") != 1
            or existing.get("request_id") != request_id.lower()
            or not isinstance(existing.get("recorded_at"), str)
            or not existing.get("recorded_at")
            or (
                existing.get("identity_mode") == "trusted_release"
                and not COMMIT_SHA_RE.fullmatch(str(existing_commit or ""))
            )
            or (
                existing.get("identity_mode") == "trusted_release"
                and (
                    existing.get("slot_id") is not None
                    or existing.get("inventory_sha256") is not None
                )
            )
            or existing.get("identity_mode")
            not in {"trusted_release", "inventory_bound"}
            or not existing_lineage_valid
            or not existing_family_valid
        ):
            raise BridgeError(
                "source_handoff_conflict",
                "Installed source handoff evidence is contradictory.",
            )
    else:
        atomic_write_json(identity_path, identity)
    request_path = control_dir / "schema-update-request.json"
    existing_request = read_json_object(request_path, missing_ok=True)
    if existing_request is not None:
        if (
            existing_request.get("request_id") == request_id
            and (
                set(existing_request) != set(request)
                or type(existing_request.get("requested_at")) is not str
                or not existing_request["requested_at"]
                or any(
                    existing_request.get(field) != request.get(field)
                    for field in request
                    if field != "requested_at"
                )
            )
        ):
            raise BridgeError(
                "source_handoff_request_conflict",
                "Normalized schema update request is contradictory.",
            )
        if existing_request.get("request_id") != request_id:
            atomic_write_json(request_path, request)
    else:
        atomic_write_json(request_path, request)
    return identity


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            while True:
                chunk = stream.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
    except OSError as exc:
        raise BridgeError(
            "slot_evidence_unavailable",
            "Pre-update release-slot evidence could not be read.",
        ) from exc
    return digest.hexdigest()


def load_slot_engine(source_dir: Path):
    module_path = source_dir / "scripts/km-vms-release-slots.py"
    if module_path.is_symlink() or not module_path.is_file():
        raise BridgeError(
            "slot_engine_missing",
            "Release-slot activation engine is unavailable.",
        )
    spec = importlib.util.spec_from_file_location(
        "km_vms_release_slots_runtime",
        module_path,
    )
    if spec is None or spec.loader is None:
        raise BridgeError(
            "slot_engine_missing",
            "Release-slot activation engine could not be loaded.",
        )
    module = importlib.util.module_from_spec(spec)
    try:
        _exec_module_without_bytecode(spec, module)
    except Exception as exc:
        raise BridgeError(
            "slot_engine_invalid",
            "Release-slot activation engine is invalid.",
        ) from exc
    return module


def load_stable_bootstrap(app_dir: Path):
    module_path = (
        app_dir
        / "data/update-runtime/bootstrap/current/km-vms-bootstrap.py"
    )
    if module_path.is_symlink() or not module_path.is_file():
        raise BridgeError(
            "stable_bootstrap_missing",
            "Stable bootstrap authority is unavailable.",
        )
    spec = importlib.util.spec_from_file_location(
        "km_vms_stable_bootstrap_runtime",
        module_path,
    )
    if spec is None or spec.loader is None:
        raise BridgeError(
            "stable_bootstrap_invalid",
            "Stable bootstrap authority cannot be loaded.",
        )
    module = importlib.util.module_from_spec(spec)
    try:
        _exec_module_without_bytecode(spec, module)
    except Exception as exc:
        raise BridgeError(
            getattr(exc, "code", "stable_bootstrap_invalid"),
            "Stable bootstrap authority is invalid.",
        ) from exc
    return module


def load_source_bootstrap(source_dir: Path):
    module_path = source_dir / "scripts/km-vms-bootstrap.py"
    if module_path.is_symlink() or not module_path.is_file():
        raise BridgeError(
            "stable_bootstrap_missing",
            "Target bootstrap authority is unavailable.",
        )
    spec = importlib.util.spec_from_file_location(
        "km_vms_target_bootstrap_runtime",
        module_path,
    )
    if spec is None or spec.loader is None:
        raise BridgeError(
            "stable_bootstrap_invalid",
            "Target bootstrap authority cannot be loaded.",
        )
    module = importlib.util.module_from_spec(spec)
    try:
        _exec_module_without_bytecode(spec, module)
    except Exception as exc:
        raise BridgeError(
            getattr(exc, "code", "stable_bootstrap_invalid"),
            "Target bootstrap authority is invalid.",
        ) from exc
    return module


def resolve_stable_project_name(
    app_dir: Path,
    supplied: str | None = None,
) -> str:
    bootstrap = load_stable_bootstrap(app_dir)
    try:
        return require_project_name(
            bootstrap.read_project_name(app_dir, supplied)
        )
    except Exception as exc:
        raise BridgeError(
            getattr(exc, "code", "project_identity_invalid"),
            "Compose project identity could not be resolved safely.",
        ) from exc


def set_writer_policy_fence(
    app_dir: Path,
    project_name: str,
    *,
    enabled: bool,
) -> None:
    bootstrap = load_stable_bootstrap(app_dir)
    try:
        bootstrap.set_writer_fence(
            app_dir,
            project_name,
            enabled=enabled,
        )
    except Exception as exc:
        raise BridgeError(
            getattr(exc, "code", "writer_fence_failed"),
            "Database-writer restart policy could not be fenced safely.",
        ) from exc


def writer_policy_fence_active(app_dir: Path) -> bool:
    bootstrap = load_stable_bootstrap(app_dir)
    try:
        return bool(bootstrap.writer_isolation_active(app_dir))
    except Exception as exc:
        raise BridgeError(
            getattr(exc, "code", "writer_fence_evidence_invalid"),
            "Database-writer isolation evidence is unavailable.",
        ) from exc


def _parse_command_json(
    result: subprocess.CompletedProcess[str],
    *,
    error_code: str,
    error_message: str,
) -> dict[str, Any]:
    try:
        payload = json.loads(result.stdout)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise BridgeError(error_code, error_message) from exc
    if type(payload) is not dict:
        raise BridgeError(error_code, error_message)
    return payload


def _compose_container_id(
    compose: Sequence[str],
    service: str,
    *,
    env: dict[str, str] | None = None,
) -> str:
    result = run_command(
        [*compose, "ps", "-q", service],
        timeout=30,
        error_code="slot_image_evidence_missing",
        error_message="A required pre-update service has no exact running container.",
        env=env,
    )
    container_id = result.stdout.strip().lower()
    if not CONTAINER_ID_RE.fullmatch(container_id):
        raise BridgeError(
            "slot_image_evidence_missing",
            "A required pre-update service has no exact running container.",
        )
    return container_id


def _compose_services(
    compose: Sequence[str],
    *,
    env: dict[str, str] | None = None,
) -> list[str]:
    result = run_command(
        [*compose, "config", "--services"],
        timeout=60,
        error_code="slot_compose_evidence_failed",
        error_message="Compose service inventory could not be captured.",
        env=env,
    )
    services = sorted(
        {
            line.strip()
            for line in result.stdout.splitlines()
            if line.strip()
        }
    )
    if (
        not services
        or len(services) > 64
        or any(not re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", item) for item in services)
    ):
        raise BridgeError(
            "slot_compose_evidence_failed",
            "Compose service inventory is invalid.",
        )
    return services


def _normalized_compose_digest(
    rendered: str,
    *,
    app_dir: Path,
    source_dir: Path,
) -> str:
    normalized = rendered.replace("\r\n", "\n")
    try:
        payload = json.loads(normalized)
    except (TypeError, ValueError):
        payload = None  # Older NAS Compose can still return YAML for --format json.
    if isinstance(payload, dict):
        def defaults(value: Any) -> Any:
            if isinstance(value, list):
                return [defaults(item) for item in value]
            if not isinstance(value, dict):
                return value
            result = {key: defaults(item) for key, item in value.items()}
            if result.get("type") == "bind" and "source" in result and "target" in result:
                # Compose's documented default is true. Explicit false and all
                # other mount/security settings remain part of the fingerprint.
                result["bind"] = {"create_host_path": True, **result.get("bind", {})}
            return result
        payload = defaults(payload)
        for service in payload.get("services", {}).values():
            environment = service.get("environment", {})
            for key in ("KMVMS_UPDATE_SOURCE_PRIVATE", "KM_VMS_GITHUB_PRIVATE"):
                if key in environment and str(environment[key]).lower() in {"0", "1", "true", "false"}:
                    environment[key] = str(environment[key]).lower() in {"1", "true"}
            if "KM_VMS_UPDATE_CONTROL_REQUEST_ID" in environment:
                request = str(environment["KM_VMS_UPDATE_CONTROL_REQUEST_ID"] or "")
                if request and not REQUEST_ID_RE.fullmatch(request):
                    raise BridgeError("slot_compose_evidence_failed", "Compose request authority is invalid.")
                # Per-operation identity is checked against the journal/request,
                # not treated as an immutable installation configuration option.
                environment["KM_VMS_UPDATE_CONTROL_REQUEST_ID"] = REQUEST_ID_COMPOSE_TOKEN
        normalized = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    source_text = str(source_dir.resolve())
    app_text = str(app_dir.resolve())
    mapped_source_text = str(
        mapped_compose_project_directory(app_dir, source_dir)
    )
    mapped_app_text = str(
        mapped_compose_project_directory(app_dir, app_dir)
    )
    if source_text == app_text:
        replacements = [
            (source_text, "${KM_VMS_STABLE_LEGACY_SOURCE}"),
            (mapped_source_text, "${KM_VMS_STABLE_LEGACY_SOURCE}"),
        ]
    else:
        replacements = [
            (source_text, "${KM_VMS_PRODUCT_SOURCE}"),
            (mapped_source_text, "${KM_VMS_PRODUCT_SOURCE}"),
            (app_text, "${KM_VMS_STABLE_APP_DIR}"),
            (mapped_app_text, "${KM_VMS_STABLE_APP_DIR}"),
        ]
    replacements = sorted(
        set(replacements),
        key=lambda item: len(item[0]),
        reverse=True,
    )
    for observed, token in replacements:
        normalized = normalized.replace(observed, token)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _normalize_current_compose_contract(
    value: Any,
    *,
    app_dir: Path,
    source_dir: Path,
    request_id: str,
    adopted_final_source: Path | None = None,
    service_name: str | None = None,
) -> Any:
    if isinstance(value, dict):
        normalized_value = value
        if service_name and adopted_final_source is not None:
            target = value.get("target")
            source = value.get("source")
            expected_relative = {
                "schema-update": {
                    "/app/release": "release",
                    "/app/.km-vms-release.json": ".km-vms-release.json",
                    "/app/.km-vms-source.json": ".km-vms-source.json",
                },
                "api": {
                    "/app/release": "release",
                    "/app/.km-vms-release.json": ".km-vms-release.json",
                    "/app/.km-vms-source.json": ".km-vms-source.json",
                },
                "nginx": {
                    "/etc/nginx/conf.d/default.conf": "deploy/nginx/default.conf",
                    "/etc/nginx/update-recovery.html": "deploy/nginx/update-recovery.html",
                },
            }.get(service_name, {}).get(target)
            if (
                value.get("type") == "bind"
                and isinstance(source, str)
                and expected_relative is not None
                and Path(source).is_absolute()
                and Path(source).resolve()
                == (adopted_final_source / expected_relative).resolve()
            ):
                normalized_value = {
                    **value,
                    "source": str((app_dir / expected_relative).resolve()),
                }
        result: dict[str, Any] = {}
        for key, item in normalized_value.items():
            if service_name is None and key == "services" and isinstance(item, dict):
                result[key] = {
                    name: _normalize_current_compose_contract(
                        service,
                        app_dir=app_dir,
                        source_dir=source_dir,
                        request_id=request_id,
                        adopted_final_source=adopted_final_source,
                        service_name=name,
                    )
                    for name, service in item.items()
                }
            else:
                result[key] = _normalize_current_compose_contract(
                    item,
                    app_dir=app_dir,
                    source_dir=source_dir,
                    request_id=request_id,
                    adopted_final_source=adopted_final_source,
                    service_name=service_name,
                )
        return result
    if isinstance(value, list):
        return [
            _normalize_current_compose_contract(
                item,
                app_dir=app_dir,
                source_dir=source_dir,
                request_id=request_id,
                adopted_final_source=adopted_final_source,
                service_name=service_name,
            )
            for item in value
        ]
    if not isinstance(value, str):
        return value
    normalized = value
    source_text = str(source_dir.resolve())
    app_text = str(app_dir.resolve())
    mapped_source_text = str(
        mapped_compose_project_directory(app_dir, source_dir)
    )
    mapped_app_text = str(
        mapped_compose_project_directory(app_dir, app_dir)
    )
    if source_text != app_text:
        for observed in sorted(
            {source_text, mapped_source_text},
            key=len,
            reverse=True,
        ):
            normalized = normalized.replace(observed, app_text)
    if mapped_app_text != app_text:
        normalized = normalized.replace(mapped_app_text, app_text)
    return normalized.replace(request_id, REQUEST_ID_COMPOSE_TOKEN)


def _current_compose_security_contract(
    compose: Sequence[str],
    *,
    app_dir: Path,
    source_dir: Path,
    request_id: str,
    adopted_final_source: Path | None = None,
) -> dict[str, Any]:
    rendered = run_command(
        [*compose, "config", "--format", "json"],
        timeout=60,
        error_code="slot_compose_evidence_failed",
        error_message="Current Compose security contract could not be captured.",
    )
    try:
        payload = json.loads(rendered.stdout)
    except json.JSONDecodeError:
        # TerraMaster Compose 2.25 can accept ``--format json`` yet emit its
        # canonical YAML.  Compare a path-normalized digest of that complete
        # output instead of weakening the adoption check or requiring a host
        # YAML package that is not portable to every supported NAS.
        normalized = rendered.stdout.replace("\r\n", "\n")
        if (
            not normalized.strip()
            or "\x00" in normalized
            or "\nservices:\n" not in f"\n{normalized}"
        ):
            raise BridgeError(
                "slot_compose_evidence_failed",
                "Current Compose security contract is invalid.",
            )
        app_text = str(app_dir.resolve())
        mapped_app_text = str(
            mapped_compose_project_directory(app_dir, app_dir)
        )
        replacements: set[str] = {mapped_app_text}
        if source_dir.resolve() != app_dir.resolve():
            replacements.update(
                {
                    str(source_dir.resolve()),
                    str(
                        mapped_compose_project_directory(
                            app_dir,
                            source_dir,
                        )
                    ),
                }
            )
        if adopted_final_source is not None:
            replacements.update(
                {
                    str(adopted_final_source.resolve()),
                    str(
                        mapped_compose_project_directory(
                            app_dir,
                            adopted_final_source,
                        )
                    ),
                }
            )
        for observed in sorted(
            (item for item in replacements if item != app_text),
            key=len,
            reverse=True,
        ):
            normalized = normalized.replace(observed, app_text)
        normalized = normalized.replace(
            request_id,
            REQUEST_ID_COMPOSE_TOKEN,
        )
        return {
            "schema_version": 1,
            "format": "canonical_yaml_sha256",
            "sha256": hashlib.sha256(
                normalized.encode("utf-8")
            ).hexdigest(),
        }
    if type(payload) is not dict or type(payload.get("services")) is not dict:
        raise BridgeError(
            "slot_compose_evidence_failed",
            "Current Compose security contract is invalid.",
        )
    return _normalize_current_compose_contract(
        payload,
        app_dir=app_dir,
        source_dir=source_dir,
        request_id=request_id,
        adopted_final_source=adopted_final_source,
    )


def _historical_compose_evidence_matches(
    historical: Any,
    current: dict[str, Any],
) -> bool:
    if type(historical) is not dict or set(historical) != set(current):
        return False
    if any(
        type(historical.get(key)) is not str
        or not re.fullmatch(r"[0-9a-f]{64}", historical[key])
        or type(current.get(key)) is not str
        or not re.fullmatch(r"[0-9a-f]{64}", current[key])
        for key in REQUEST_SCOPED_COMPOSE_EVIDENCE_FIELDS
    ):
        return False
    return all(
        historical[key] == value
        for key, value in current.items()
        if key not in REQUEST_SCOPED_COMPOSE_EVIDENCE_FIELDS
    )


def _reused_adopted_evidence_matches(
    manifest: dict[str, Any],
    *,
    compose_evidence: dict[str, Any],
    image_evidence: dict[str, Any],
    health_evidence: dict[str, Any],
    installed_identity: dict[str, Any],
) -> bool:
    return (
        _historical_compose_evidence_matches(
            manifest.get("compose_evidence"),
            compose_evidence,
        )
        and manifest.get("image_evidence") == image_evidence
        and manifest.get("pre_update_health") == health_evidence
        and manifest.get("declared_identity")
        == {
            "version": str(installed_identity["installed_version"]),
            "commit": str(installed_identity["installed_commit"]),
        }
    )


def _archive_override_evidence(app_dir: Path, project_name: str) -> tuple[bool, str | None]:
    archive_override = protected_archive_override(app_dir, project_name)
    return archive_override is not None, _sha256_file(archive_override) if archive_override is not None else None


def capture_pre_update_slot_evidence(
    app_dir: Path,
    *,
    project_name: str,
    request_id: str,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    ensure_docker_runtime()
    compose = compose_base(
        app_dir,
        project_name,
        source_dir=app_dir,
        include_archive_override=True,
    )
    config = run_command(
        [*compose, "config", "--format", "json"],
        timeout=60,
        error_code="slot_compose_evidence_failed",
        error_message="Current Compose plan could not be captured before target build.",
    )
    services = _compose_services(compose)
    if not set(LEGACY_REQUIRED_IMAGE_SERVICES).issubset(services):
        raise BridgeError(
            "slot_compose_evidence_failed",
            "Current Compose plan lacks a required rollback service.",
        )
    archive_attached, archive_digest = _archive_override_evidence(app_dir, project_name)
    current_plan_digest = _normalized_compose_digest(
        config.stdout,
        app_dir=app_dir,
        source_dir=app_dir,
    )
    current_security_contract = _current_compose_security_contract(
        compose,
        app_dir=app_dir,
        source_dir=app_dir,
        request_id=request_id,
    )
    compose_evidence = {
        "schema_version": 1,
        "project_name": project_name,
        "project_directory": "source",
        "captured_plan_sha256": current_plan_digest,
        "slot_plan_sha256": current_plan_digest,
        "archive_override_attached": archive_attached,
        "archive_override_sha256": archive_digest,
        "runtime_override_sha256": None,
        "shared_root_contract": "stable_app_dir_v1",
        "services": services,
    }

    image_services: dict[str, Any] = {}
    evidence_services = [
        *LEGACY_REQUIRED_IMAGE_SERVICES,
        *(
            service
            for service in OPTIONAL_PERSISTENT_IMAGE_SERVICES
            if service in services
        ),
    ]
    for service in evidence_services:
        container_id = _compose_container_id(compose, service)
        inspected = run_command(
            ["docker", "inspect", container_id],
            timeout=30,
            error_code="slot_image_evidence_failed",
            error_message="A required pre-update service image could not be inspected.",
        )
        try:
            rows = json.loads(inspected.stdout)
            row = rows[0]
            image_id = str(row["Image"]).lower()
            image_ref = str(row["Config"]["Image"])
            state = row["State"]
        except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
            raise BridgeError(
                "slot_image_evidence_failed",
                "A required pre-update service image returned invalid evidence.",
            ) from exc
        if not IMAGE_ID_RE.fullmatch(image_id) or not image_ref:
            raise BridgeError(
                "slot_image_evidence_failed",
                "A required pre-update service image is not exact.",
            )
        if state.get("Running") is not True:
            raise BridgeError(
                "slot_current_runtime_unhealthy",
                "Current core services must be running before legacy adoption.",
            )
        if service == "api":
            health = state.get("Health")
            if type(health) is not dict or health.get("Status") != "healthy":
                raise BridgeError(
                    "slot_current_runtime_unhealthy",
                    "Current API must be healthy before legacy adoption.",
                )
        image_services[service] = {
            "image_id": image_id,
            "source_image_ref": image_ref,
        }

    identity_digest = run_command(
        [
            *compose,
            "exec",
            "-T",
            "api",
            "python3",
            "-c",
            (
                "import hashlib;"
                "from pathlib import Path;"
                "print(hashlib.sha256("
                "Path('/app/.km-vms-release.json').read_bytes()"
                ").hexdigest())"
            ),
        ],
        timeout=30,
        error_code="slot_api_identity_unavailable",
        error_message="API-visible pre-update release identity could not be captured.",
    ).stdout.strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", identity_digest):
        raise BridgeError(
            "slot_api_identity_unavailable",
            "API-visible pre-update release identity is invalid.",
        )
    host_identity = app_dir / ".km-vms-release.json"
    if (
        host_identity.is_symlink()
        or not host_identity.is_file()
        or _sha256_file(host_identity) != identity_digest
    ):
        raise BridgeError(
            "slot_api_identity_mismatch",
            "Host and API-visible pre-update release identities differ.",
        )
    image_evidence = {
        "schema_version": 1,
        "services": image_services,
    }
    health_evidence = {
        "schema_version": 1,
        "status": "healthy",
        "api_visible_identity_sha256": identity_digest,
        "core_services": ["api", "nginx", "recorder", "web"],
    }
    return (
        compose_evidence,
        image_evidence,
        health_evidence,
        current_security_contract,
    )


def preserve_slot_images(
    image_evidence: dict[str, Any],
    *,
    project_name: str,
    slot_id: str,
) -> dict[str, Any]:
    services = image_evidence.get("services")
    if (
        image_evidence.get("schema_version") != 1
        or type(services) is not dict
        or not services
        or not re.fullmatch(
            r"(?:release-[0-9a-f]{40}|adopted-[0-9a-f]{64}|initial-[0-9a-f]{64})",
            slot_id,
        )
    ):
        raise BridgeError(
            "slot_image_evidence_failed",
            "Immutable image alias input is invalid.",
        )
    result: dict[str, Any] = {"schema_version": 1, "services": {}}
    for service, item in sorted(services.items()):
        image_id = str(item.get("image_id") or "").lower()
        source_ref = str(item.get("source_image_ref") or "")
        if (
            not re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", str(service))
            or not IMAGE_ID_RE.fullmatch(image_id)
            or not source_ref
        ):
            raise BridgeError(
                "slot_image_evidence_failed",
                "Immutable image alias input is invalid.",
            )
        immutable_ref = (
            f"km-vms-{project_name}-slot-{service}:{slot_id}"
        )
        existing = run_command(
            [
                "docker",
                "image",
                "inspect",
                "--format",
                "{{.Id}}",
                immutable_ref,
            ],
            timeout=30,
            error_code="slot_image_alias_failed",
            error_message="Immutable release-slot image alias could not be inspected.",
            check=False,
        )
        if existing.returncode == 0:
            if existing.stdout.strip().lower() != image_id:
                raise BridgeError(
                    "slot_image_alias_conflict",
                    "An immutable release-slot image alias already points elsewhere.",
                )
        else:
            run_command(
                ["docker", "image", "tag", image_id, immutable_ref],
                timeout=30,
                error_code="slot_image_alias_failed",
                error_message="Exact pre-update image could not be preserved.",
            )
        verified = run_command(
            [
                "docker",
                "image",
                "inspect",
                "--format",
                "{{.Id}}",
                immutable_ref,
            ],
            timeout=30,
            error_code="slot_image_alias_failed",
            error_message="Immutable release-slot image alias could not be verified.",
        ).stdout.strip().lower()
        if verified != image_id:
            raise BridgeError(
                "slot_image_alias_failed",
                "Immutable release-slot image alias changed during verification.",
            )
        result["services"][service] = {
            "image_id": image_id,
            "source_image_ref": source_ref,
            "immutable_image_ref": immutable_ref,
        }
    return result


def prepare_legacy_adopted_slot(
    *,
    app_dir: Path,
    target_source_dir: Path,
    request_id: str,
    installed_identity: dict[str, Any],
    project_name: str,
) -> str:
    slot_tool = target_source_dir / "scripts/km-vms-release-slots.py"
    if slot_tool.is_symlink() or not slot_tool.is_file():
        raise BridgeError(
            "slot_engine_missing",
            "Trusted target release has no release-slot engine.",
        )
    project_name = require_project_name(project_name)
    (
        compose_evidence,
        captured_images,
        health_evidence,
        current_security_contract,
    ) = (
        capture_pre_update_slot_evidence(
            app_dir,
            project_name=project_name,
            request_id=request_id,
        )
    )
    inspect_result = run_command(
        [
            "python3",
            str(slot_tool),
            "inspect",
            "--app-dir",
            str(app_dir),
        ],
        timeout=30,
        error_code="slot_layout_prepare_failed",
        error_message="Stable release-slot layout could not be prepared.",
    )
    inspect_payload = _parse_command_json(
        inspect_result,
        error_code="slot_layout_prepare_failed",
        error_message="Stable release-slot layout returned invalid evidence.",
    )
    if inspect_payload.get("activation_cli_enabled") is not True:
        raise BridgeError(
            "slot_activation_unavailable",
            "Trusted target release does not provide the Stage C activation engine.",
        )

    evidence_root = app_dir / "data/update-runtime/staging"
    with tempfile.TemporaryDirectory(
        prefix=".legacy-evidence-",
        dir=evidence_root,
    ) as temporary:
        temporary_root = Path(temporary)
        services_path = temporary_root / "services.json"
        compose_path = temporary_root / "compose.json"
        image_path = temporary_root / "images.json"
        health_path = temporary_root / "health.json"
        atomic_write_json(
            services_path,
            {"services": compose_evidence["services"]},
        )
        stage_result = run_command(
            [
                "python3",
                str(slot_tool),
                "stage-adopted",
                "--app-dir",
                str(app_dir),
                "--request-id",
                request_id,
                "--declared-version",
                str(installed_identity["installed_version"]),
                "--declared-commit",
                str(installed_identity["installed_commit"]),
            ],
            timeout=300,
            error_code="slot_adoption_snapshot_failed",
            error_message="Exact pre-update source snapshot could not be materialized.",
        )
        stage_payload = _parse_command_json(
            stage_result,
            error_code="slot_adoption_snapshot_failed",
            error_message="Pre-update source snapshot returned invalid evidence.",
        )
        slot_id = str(stage_payload.get("slot_id") or "")
        if not re.fullmatch(r"adopted-[0-9a-f]{64}", slot_id):
            raise BridgeError(
                "slot_adoption_snapshot_failed",
                "Pre-update source snapshot has an invalid adopted slot identity.",
            )
        source_path = Path(str(stage_payload.get("source_path") or ""))
        if not source_path.is_absolute() or not source_path.is_dir():
            raise BridgeError(
                "slot_adoption_snapshot_failed",
                "Pre-update source snapshot path is invalid.",
            )

        if stage_payload.get("status") == "staged":
            runtime_result = run_command(
                [
                    "python3",
                    str(slot_tool),
                    "prepare-adopted-runtime",
                    "--app-dir",
                    str(app_dir),
                    "--request-id",
                    request_id,
                    "--services-file",
                    str(services_path),
                ],
                timeout=30,
                error_code="slot_runtime_override_failed",
                error_message="Stable-root runtime override could not be prepared.",
            )
            runtime_payload = _parse_command_json(
                runtime_result,
                error_code="slot_runtime_override_failed",
                error_message="Stable-root runtime override returned invalid evidence.",
            )
            runtime_override = Path(
                str(runtime_payload.get("override_path") or "")
            )
            runtime_digest = str(runtime_payload.get("sha256") or "")
        elif stage_payload.get("status") == "reused":
            manifest = stage_payload.get("manifest")
            if type(manifest) is not dict:
                raise BridgeError(
                    "slot_adoption_snapshot_failed",
                    "Reused adopted slot returned no immutable manifest.",
                )
            runtime_override = (
                app_dir
                / "data/update-runtime/slots"
                / slot_id
                / "docker-compose.runtime-override.yml"
            )
            runtime_digest = str(
                manifest.get("compose_evidence", {}).get(
                    "runtime_override_sha256"
                )
                or ""
            )
        else:
            raise BridgeError(
                "slot_adoption_snapshot_failed",
                "Pre-update source snapshot did not reach a reusable state.",
            )
        if (
            not runtime_override.is_absolute()
            or runtime_override.is_symlink()
            or not runtime_override.is_file()
            or _sha256_file(runtime_override) != runtime_digest
        ):
            raise BridgeError(
                "slot_runtime_override_failed",
                "Stable-root runtime override evidence is contradictory.",
            )

        slot_compose = compose_base(
            app_dir,
            project_name,
            source_dir=source_path,
            runtime_override=runtime_override,
            include_archive_override=True,
        )
        slot_config = run_command(
            [*slot_compose, "config", "--format", "json"],
            timeout=60,
            error_code="slot_compose_evidence_failed",
            error_message="Adopted slot Compose plan could not be validated.",
        )
        if _compose_services(slot_compose) != compose_evidence["services"]:
            raise BridgeError(
                "slot_compose_evidence_failed",
                "Adopted slot changed the current Compose service set.",
            )
        slot_security_contract = _current_compose_security_contract(
            slot_compose,
            app_dir=app_dir,
            source_dir=source_path,
            request_id=request_id,
            adopted_final_source=(
                app_dir
                / "data/update-runtime/slots"
                / slot_id
                / "source"
            ),
        )
        if slot_security_contract != current_security_contract:
            raise BridgeError(
                "slot_adoption_conflict",
                "Existing adopted slot no longer matches the running legacy source.",
            )
        compose_evidence["slot_plan_sha256"] = _normalized_compose_digest(
            slot_config.stdout,
            app_dir=app_dir,
            source_dir=source_path,
        )
        compose_evidence["runtime_override_sha256"] = runtime_digest
        image_evidence = preserve_slot_images(
            captured_images,
            project_name=project_name,
            slot_id=slot_id,
        )

        if stage_payload.get("status") == "reused":
            if not _reused_adopted_evidence_matches(
                manifest,
                compose_evidence=compose_evidence,
                image_evidence=image_evidence,
                health_evidence=health_evidence,
                installed_identity=installed_identity,
            ):
                raise BridgeError(
                    "slot_adoption_conflict",
                    "Existing adopted slot no longer matches the running legacy source.",
                )
            return slot_id

        atomic_write_json(compose_path, compose_evidence)
        atomic_write_json(image_path, image_evidence)
        atomic_write_json(health_path, health_evidence)
        finalize_result = run_command(
            [
                "python3",
                str(slot_tool),
                "finalize",
                "--app-dir",
                str(app_dir),
                "--request-id",
                request_id,
                "--compose-evidence-file",
                str(compose_path),
                "--image-evidence-file",
                str(image_path),
                "--health-evidence-file",
                str(health_path),
            ],
            timeout=300,
            error_code="slot_adoption_finalize_failed",
            error_message="Exact pre-update release slot could not be finalized.",
        )
        finalized = _parse_command_json(
            finalize_result,
            error_code="slot_adoption_finalize_failed",
            error_message="Final pre-update release slot returned invalid evidence.",
        )
    if (
        finalized.get("slot_id") != slot_id
        or finalized.get("status") not in {"published", "reused"}
    ):
        raise BridgeError(
            "slot_adoption_finalize_failed",
            "Final pre-update release slot evidence is contradictory.",
        )
    return slot_id


def bind_legacy_adopted_slot_as_active(
    *,
    app_dir: Path,
    slot_id: str,
    engine: Any,
) -> None:
    """Make the exact adopted legacy runtime the activation baseline."""

    try:
        active = engine.read_active_slot(app_dir)
        if active is None:
            engine.atomic_switch_pointer(app_dir, slot_id)
            active = engine.read_active_slot(app_dir)
    except Exception as exc:
        raise BridgeError(
            getattr(exc, "code", "active_pointer_switch_failed"),
            "The adopted pre-update release could not become the active runtime baseline.",
        ) from exc
    if active is None or active[0] != slot_id:
        raise BridgeError(
            "activation_previous_binding_mismatch",
            "The adopted pre-update release is not the active runtime baseline.",
        )


def _compose_image_refs(
    compose: Sequence[str],
    *,
    env: dict[str, str],
) -> dict[str, str]:
    result = run_command(
        [*compose, "config", "--format", "json"],
        timeout=60,
        error_code="slot_compose_evidence_failed",
        error_message="Target Compose image plan could not be resolved.",
        env=env,
    )
    try:
        payload = json.loads(result.stdout)
        services = payload["services"]
    except json.JSONDecodeError:
        # TerraMaster's standalone Compose 2.25 advertises --format json but
        # can still emit canonical YAML.  Parse only the immediate service
        # names and image scalars needed for immutable image evidence.
        services = {}
        in_services = False
        current_service = ""
        for line in result.stdout.replace("\r\n", "\n").splitlines():
            if line == "services:":
                in_services = True
                current_service = ""
                continue
            if not in_services:
                continue
            if line and not line.startswith(" "):
                break
            service_match = re.fullmatch(
                r"  ([a-z][a-z0-9_-]{0,62}):",
                line,
            )
            if service_match:
                current_service = service_match.group(1)
                if current_service in services:
                    raise BridgeError(
                        "slot_compose_evidence_failed",
                        "Target Compose image plan is ambiguous.",
                    )
                services[current_service] = {}
                continue
            image_match = re.fullmatch(r"    image: (.+)", line)
            if image_match and current_service:
                image = image_match.group(1).strip()
                if (
                    not image
                    or any(character.isspace() for character in image)
                    or any(character in image for character in "\x00\r\n")
                    or "image" in services[current_service]
                ):
                    raise BridgeError(
                        "slot_compose_evidence_failed",
                        "Target Compose image plan is invalid.",
                    )
                services[current_service]["image"] = image
    except (KeyError, TypeError) as exc:
        raise BridgeError(
            "slot_compose_evidence_failed",
            "Target Compose image plan is invalid.",
        ) from exc
    if type(services) is not dict:
        raise BridgeError(
            "slot_compose_evidence_failed",
            "Target Compose image plan is invalid.",
        )
    refs: dict[str, str] = {}
    for service, item in services.items():
        if (
            type(service) is not str
            or type(item) is not dict
            or type(item.get("image")) is not str
            or not item["image"]
        ):
            raise BridgeError(
                "slot_compose_evidence_failed",
                "Target Compose image plan is incomplete.",
            )
        refs[service] = item["image"]
    return refs


def _image_id_for_ref(image_ref: str) -> str:
    result = run_command(
        [
            "docker",
            "image",
            "inspect",
            "--format",
            "{{.Id}}",
            image_ref,
        ],
        timeout=30,
        error_code="slot_image_evidence_missing",
        error_message="A prepared target image is unavailable.",
    )
    image_id = result.stdout.strip().lower()
    if not IMAGE_ID_RE.fullmatch(image_id):
        raise BridgeError(
            "slot_image_evidence_failed",
            "A prepared target image has invalid identity evidence.",
        )
    return image_id


def verify_immutable_images(image_evidence: dict[str, Any]) -> None:
    services = image_evidence.get("services")
    if type(services) is not dict or not services:
        raise BridgeError(
            "slot_image_evidence_failed",
            "Immutable image evidence is unavailable.",
        )
    for item in services.values():
        if type(item) is not dict:
            raise BridgeError(
                "slot_image_evidence_failed",
                "Immutable image evidence is invalid.",
            )
        expected = str(item.get("image_id") or "").lower()
        immutable_ref = str(item.get("immutable_image_ref") or "")
        if (
            not IMAGE_ID_RE.fullmatch(expected)
            or not immutable_ref
            or _image_id_for_ref(immutable_ref) != expected
        ):
            raise BridgeError(
                "slot_image_evidence_missing",
                "An immutable release-slot image is no longer available.",
            )


def bridge_source_root() -> Path:
    root = Path(__file__).resolve().parent.parent
    if not (root / "docker-compose.yml").is_file():
        raise BridgeError(
            "bridge_source_invalid",
            "Update bridge product source is unavailable.",
        )
    return root


def slot_record(
    app_dir: Path,
    slot_id: str,
    *,
    engine: Any,
) -> tuple[Path, Path, dict[str, Any]]:
    slot_root = app_dir / "data/update-runtime/slots" / slot_id
    try:
        manifest = engine.validate_slot(
            slot_root,
            expected_slot_id=slot_id,
        )
    except Exception as exc:
        raise BridgeError(
            getattr(exc, "code", "slot_manifest_invalid"),
            "Immutable release slot is unavailable or invalid.",
        ) from exc
    source_dir = slot_root / "source"
    return slot_root, source_dir, manifest


def slot_environment(project_name: str, slot_id: str) -> dict[str, str]:
    env = os.environ.copy()
    env["COMPOSE_PROJECT_NAME"] = project_name
    env["KM_VMS_RELEASE_IMAGE_TAG"] = slot_id
    return env


def mapped_compose_project_directory(
    app_dir: Path,
    source_dir: Path,
) -> Path:
    """Map a helper-container source path to the daemon's host namespace.

    Compose reads ``-f`` files through the helper container, but relative bind
    sources are interpreted by the Docker daemon.  The stable app root is
    mounted at ``/host-app`` and its exact host path is supplied separately;
    only the project-directory namespace needs translation.
    """

    raw_host_root = str(
        os.getenv("KM_VMS_UPDATE_HOST_APP_DIR") or ""
    ).strip()
    if not raw_host_root:
        return source_dir
    host_root = Path(raw_host_root)
    if not host_root.is_absolute() or host_root == Path("/"):
        raise BridgeError(
            "host_app_binding_invalid",
            "Update-helper host app binding is invalid.",
        )
    try:
        env_lines = (app_dir / ".env").read_text(
            encoding="utf-8",
            errors="strict",
        ).splitlines()
    except (OSError, UnicodeError) as exc:
        raise BridgeError(
            "host_app_binding_invalid",
            "Installed host app binding is unavailable.",
        ) from exc
    declared = [
        line.split("=", 1)[1].strip()
        for line in env_lines
        if line.startswith("KM_VMS_HOST_APP_DIR=")
    ]
    if declared != [raw_host_root]:
        raise BridgeError(
            "host_app_binding_invalid",
            "Update-helper host app binding contradicts installed state.",
        )
    try:
        relative = source_dir.resolve().relative_to(app_dir.resolve())
    except (OSError, ValueError) as exc:
        raise BridgeError(
            "host_app_binding_invalid",
            "Compose product source escaped the stable app binding.",
        ) from exc
    return host_root / relative


def write_slot_image_override(
    destination: Path,
    manifest: dict[str, Any],
    *,
    service_images: dict[str, str] | None = None,
) -> Path:
    services = manifest.get("image_evidence", {}).get("services")
    if type(services) is not dict or not services:
        raise BridgeError(
            "slot_image_evidence_failed",
            "Immutable release-slot image evidence is unavailable.",
        )
    selected = {
        service: str(item.get("immutable_image_ref") or "")
        for service, item in services.items()
        if type(item) is dict
    }
    if service_images:
        selected.update(service_images)
    compose_services = set(
        manifest.get("compose_evidence", {}).get("services") or []
    )
    selected = {
        service: image
        for service, image in selected.items()
        if service in compose_services
    }
    if (
        not selected
        or any(
            not re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", service)
            or not image
            or any(char in image for char in "\r\n\x00")
            for service, image in selected.items()
        )
    ):
        raise BridgeError(
            "slot_image_evidence_failed",
            "Immutable release-slot image override is invalid.",
        )
    lines = [
        "# Generated transiently from immutable slot evidence.",
        "services:",
    ]
    for service, image in sorted(selected.items()):
        lines.extend(
            (
                f"  {service}:",
                f"    image: {json.dumps(image, ensure_ascii=True)}",
            )
        )
    atomic_write_text(destination, "\n".join(lines) + "\n")
    return destination


def slot_compose(
    app_dir: Path,
    project_name: str,
    slot_id: str,
    *,
    engine: Any,
    override_root: Path,
    with_image_override: bool,
) -> tuple[list[str], dict[str, str], Path, dict[str, Any]]:
    _slot_root, source_dir, manifest = slot_record(
        app_dir,
        slot_id,
        engine=engine,
    )
    image_override = None
    if with_image_override:
        verify_immutable_images(manifest["image_evidence"])
        image_override = write_slot_image_override(
            override_root / f"{slot_id}-images.yml",
            manifest,
        )
    env = slot_environment(project_name, slot_id)
    compose = compose_base(
        app_dir,
        project_name,
        source_dir=source_dir,
        project_directory=mapped_compose_project_directory(
            app_dir,
            source_dir,
        ),
        image_override=image_override,
        include_archive_override=True,
    )
    return compose, env, source_dir, manifest


def _inspect_running_service(
    compose: Sequence[str],
    service: str,
    *,
    env: dict[str, str],
) -> tuple[str, dict[str, Any]]:
    container_id = _compose_container_id(
        compose,
        service,
        env=env,
    )
    inspected = run_command(
        ["docker", "inspect", container_id],
        timeout=30,
        error_code="slot_runtime_evidence_failed",
        error_message="Release-slot runtime evidence is unavailable.",
    )
    try:
        row = json.loads(inspected.stdout)[0]
        image_id = str(row["Image"]).lower()
        state = row["State"]
    except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
        raise BridgeError(
            "slot_runtime_evidence_failed",
            "Release-slot runtime evidence is invalid.",
        ) from exc
    if (
        not IMAGE_ID_RE.fullmatch(image_id)
        or type(state) is not dict
        or state.get("Running") is not True
    ):
        raise BridgeError(
            "slot_runtime_unhealthy",
            "A core release-slot service is not running.",
        )
    if service == "api":
        health = state.get("Health")
        if type(health) is not dict or health.get("Status") != "healthy":
            raise BridgeError(
                "slot_runtime_unhealthy",
                "Release-slot API did not become healthy.",
            )
    return image_id, state


def _api_visible_identity_digest(
    compose: Sequence[str],
    *,
    env: dict[str, str],
) -> str:
    result = run_command(
        [
            *compose,
            "exec",
            "-T",
            "api",
            "python3",
            "-c",
            (
                "import hashlib;"
                "from pathlib import Path;"
                "print(hashlib.sha256("
                "Path('/app/.km-vms-release.json').read_bytes()"
                ").hexdigest())"
            ),
        ],
        timeout=30,
        error_code="slot_api_identity_unavailable",
        error_message="API-visible release identity is unavailable.",
        env=env,
    )
    digest = result.stdout.strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise BridgeError(
            "slot_api_identity_unavailable",
            "API-visible release identity is invalid.",
        )
    return digest


def _api_visible_release_identity(
    compose: Sequence[str],
    *,
    env: dict[str, str],
) -> dict[str, Any]:
    result = run_command(
        [
            *compose,
            "exec",
            "-T",
            "api",
            "python3",
            "-c",
            (
                "import json;"
                "from app.services.update_check import "
                "read_installed_update_state;"
                "s=read_installed_update_state();"
                "print(json.dumps({"
                "'version':s.installed_version,"
                "'commit':s.installed_commit,"
                "'metadata_status':s.release_metadata_status,"
                "'identity_validity':s.identity_validity"
                "},sort_keys=True,separators=(',',':')))"
            ),
        ],
        timeout=30,
        error_code="slot_api_identity_unavailable",
        error_message="API-visible release identity is unavailable.",
        env=env,
    )
    try:
        payload = json.loads(result.stdout)
    except (TypeError, json.JSONDecodeError) as exc:
        raise BridgeError(
            "slot_api_identity_unavailable",
            "API-visible release identity is invalid.",
        ) from exc
    if (
        type(payload) is not dict
        or set(payload)
        != {
            "version",
            "commit",
            "metadata_status",
            "identity_validity",
        }
    ):
        raise BridgeError(
            "slot_api_identity_unavailable",
            "API-visible release identity is invalid.",
        )
    return payload


def probe_slot_http(
    compose: Sequence[str],
    *,
    env: dict[str, str],
) -> None:
    """Probe service DNS from inside the Compose network, not the NAS host."""

    result = run_command(
        [
            *compose,
            "exec",
            "-T",
            "api",
            "python3",
            "-c",
            (
                "import urllib.request;"
                "urls=('http://api:8000/health',"
                "'http://nginx/api/health','http://web:3000/');"
                "responses=[urllib.request.urlopen(url,timeout=5) "
                "for url in urls];"
                "assert all(200 <= response.status < 400 "
                "for response in responses)"
            ),
        ],
        timeout=20,
        error_code="slot_runtime_unhealthy",
        error_message="Release-slot HTTP readiness failed.",
        check=False,
        env=env,
    )
    if result.returncode != 0:
        raise BridgeError(
            "slot_runtime_unhealthy",
            "Release-slot HTTP readiness failed.",
        )


def canonical_slot_deployment_context(
    app_dir: Path,
    project_name: str,
    slot_id: str,
    *,
    engine: Any,
    override_root: Path,
) -> tuple[
    list[str],
    dict[str, str],
    Path,
    dict[str, Any],
    dict[str, Any],
]:
    """Build the one canonical deployment binding used on both sides of activation."""

    compose, env, source_dir, manifest = slot_compose(
        app_dir,
        project_name,
        slot_id,
        engine=engine,
        override_root=override_root,
        with_image_override=False,
    )
    config = run_command(
        [*compose, "config", "--format", "json"],
        timeout=60,
        error_code="slot_compose_evidence_failed",
        error_message="Release-slot Compose plan is unavailable.",
        env=env,
    )
    plan_digest = _normalized_compose_digest(
        config.stdout,
        app_dir=app_dir,
        source_dir=source_dir,
    )
    _archive_attached, archive_digest = _archive_override_evidence(
        app_dir, project_name
    )
    try:
        binding = engine.build_activation_slot_binding(
            app_dir,
            slot_id,
            compose_plan_sha256=plan_digest,
            archive_override_sha256=archive_digest,
        )
        # ``None`` is real current evidence (no generated override), not a
        # request to reuse the digest captured in the immutable slot.
        binding["archive_override_sha256"] = archive_digest
        binding = engine.validate_activation_slot_binding(binding)
    except Exception as exc:
        raise BridgeError(
            getattr(
                exc,
                "code",
                "activation_slot_binding_invalid",
            ),
            "Release-slot activation binding is invalid.",
        ) from exc
    return compose, env, source_dir, manifest, binding


def capture_slot_deployment_binding(
    app_dir: Path,
    project_name: str,
    slot_id: str,
    *,
    engine: Any,
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(
        prefix="km-vms-slot-deployment-capture-",
    ) as temporary:
        *_context, binding = canonical_slot_deployment_context(
            app_dir,
            project_name,
            slot_id,
            engine=engine,
            override_root=Path(temporary),
        )
        return binding


def capture_slot_runtime_binding(
    app_dir: Path,
    project_name: str,
    slot_id: str,
    *,
    engine: Any,
    require_http: bool,
    require_helper_image: bool = False,
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(
        prefix="km-vms-slot-capture-",
    ) as temporary:
        compose, env, source_dir, manifest, binding = (
            canonical_slot_deployment_context(
                app_dir,
                project_name,
                slot_id,
                engine=engine,
                override_root=Path(temporary),
            )
        )
        image_services = manifest["image_evidence"]["services"]
        required = list(CORE_RUNTIME_SERVICES)
        if require_helper_image:
            required.append("update-helper")
        required.extend(
            service
            for service in OPTIONAL_PERSISTENT_IMAGE_SERVICES
            if service in image_services
        )
        for service in required:
            expected = image_services.get(service, {}).get("image_id")
            image_id, _state = _inspect_running_service(
                compose,
                service,
                env=env,
            )
            if image_id != expected:
                raise BridgeError(
                    "slot_runtime_image_mismatch",
                    "A running service does not use its immutable slot image.",
                )
        identity_path = source_dir / ".km-vms-release.json"
        identity = read_json_object(identity_path)
        assert identity is not None
        api_identity = _api_visible_release_identity(
            compose,
            env=env,
        )
        initial_identity = manifest.get("kind") == "initial_install_snapshot"
        expected_api_identity = {
            "version": binding["version"],
            "commit": binding["commit"],
            "metadata_status": "complete",
            "identity_validity": (
                "inventory_bound" if initial_identity else "valid"
            ),
        }
        if (
            identity.get("metadata_status") != "complete"
            or str(identity.get("version") or "")
            != binding["version"]
            or (
                identity.get("commit_sha").lower()
                if isinstance(identity.get("commit_sha"), str)
                else None
            )
            != binding["commit"]
            or (
                initial_identity
                and (
                    identity.get("identity_mode") != "inventory_bound"
                    or identity.get("slot_kind") != "initial_install_snapshot"
                    or identity.get("slot_id") != binding["slot_id"]
                )
            )
            or _sha256_file(identity_path)
            != binding["api_identity_sha256"]
            or _api_visible_identity_digest(compose, env=env)
            != binding["api_identity_sha256"]
            or api_identity != expected_api_identity
        ):
            raise BridgeError(
                "slot_runtime_identity_mismatch",
                "Release-slot identity does not match API-visible identity.",
            )
        if require_http:
            probe_slot_http(compose, env=env)
        return binding


def verify_slot_runtime(
    app_dir: Path,
    project_name: str,
    binding: dict[str, Any],
    *,
    engine: Any,
    timeout_seconds: int = 180,
    require_helper_image: bool = False,
) -> None:
    deadline = time.monotonic() + timeout_seconds
    last_error: BridgeError | None = None
    while time.monotonic() < deadline:
        try:
            observed = capture_slot_runtime_binding(
                app_dir,
                project_name,
                str(binding["slot_id"]),
                engine=engine,
                require_http=True,
                require_helper_image=require_helper_image,
            )
            if observed != binding:
                raise BridgeError(
                    "slot_runtime_evidence_mismatch",
                    "Release-slot runtime no longer matches activation evidence.",
                )
            return
        except BridgeError as exc:
            if exc.code in {"slot_runtime_evidence_mismatch", "slot_runtime_identity_mismatch", "slot_runtime_image_mismatch"}:
                # A deterministic identity/config mismatch cannot heal by
                # repeating the same comparison for three minutes.
                raise
            last_error = exc
            time.sleep(2)
    if last_error is not None:
        raise last_error
    raise BridgeError(
        "slot_runtime_unhealthy",
        "Release-slot runtime verification timed out.",
    )


def _installed_container_prefix(app_dir: Path) -> str:
    value = ""
    try:
        lines = (app_dir / ".env").read_text(
            encoding="utf-8",
            errors="strict",
        ).splitlines()
    except (OSError, UnicodeError) as exc:
        raise BridgeError(
            "container_prefix_unavailable",
            "Installed container prefix is unavailable.",
        ) from exc
    for line in lines:
        if line.startswith("KM_VMS_CONTAINER_PREFIX="):
            value = line.split("=", 1)[1].strip()
            break
    value = value or "vms"
    if not PROJECT_NAME_RE.fullmatch(value):
        raise BridgeError(
            "container_prefix_invalid",
            "Installed container prefix is invalid.",
        )
    return value


def cleanup_interrupted_compose_recreates(
    app_dir: Path,
    project_name: str,
    services: Sequence[str],
) -> int:
    """Remove only stopped Compose temporary duplicates after interruption."""

    prefix = _installed_container_prefix(app_dir)
    removed_count = 0
    for service in services:
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", service):
            raise BridgeError(
                "compose_recreate_evidence_invalid",
                "Compose recovery service identity is invalid.",
            )
        listed = run_command(
            [
                "docker",
                "ps",
                "-aq",
                "--filter",
                f"label=com.docker.compose.project={project_name}",
                "--filter",
                f"label=com.docker.compose.service={service}",
            ],
            timeout=30,
            error_code="compose_recreate_evidence_invalid",
            error_message="Interrupted Compose recreate evidence is unavailable.",
        )
        ids = [
            line.strip().lower()
            for line in listed.stdout.splitlines()
            if line.strip()
        ]
        if (
            len(ids) > 8
            or len(set(ids)) != len(ids)
            or any(not CONTAINER_ID_RE.fullmatch(item) for item in ids)
        ):
            raise BridgeError(
                "compose_recreate_evidence_invalid",
                "Interrupted Compose recreate evidence is ambiguous.",
            )
        if not ids:
            continue
        inspected = run_command(
            ["docker", "inspect", *ids],
            timeout=30,
            error_code="compose_recreate_evidence_invalid",
            error_message="Interrupted Compose recreate evidence is unavailable.",
        )
        try:
            rows = json.loads(inspected.stdout)
        except (json.JSONDecodeError, RecursionError) as exc:
            raise BridgeError(
                "compose_recreate_evidence_invalid",
                "Interrupted Compose recreate evidence is invalid.",
            ) from exc
        if type(rows) is not list or len(rows) != len(ids):
            raise BridgeError(
                "compose_recreate_evidence_invalid",
                "Interrupted Compose recreate evidence is contradictory.",
            )
        canonical_name = f"{prefix}-{service}"
        temporary_name = re.compile(
            rf"^[0-9a-f]{{12,64}}_{re.escape(canonical_name)}$"
        )
        temporary_ids: list[str] = []
        canonical_count = 0
        for row in rows:
            try:
                container_id = str(row["Id"]).lower()
                name = str(row["Name"]).removeprefix("/")
                labels = row["Config"]["Labels"]
                running = row["State"]["Running"]
            except (KeyError, TypeError) as exc:
                raise BridgeError(
                    "compose_recreate_evidence_invalid",
                    "Interrupted Compose recreate evidence is invalid.",
                ) from exc
            if (
                not CONTAINER_ID_RE.fullmatch(container_id)
                or type(labels) is not dict
                or labels.get("com.docker.compose.project") != project_name
                or labels.get("com.docker.compose.service") != service
                or type(running) is not bool
            ):
                raise BridgeError(
                    "compose_recreate_evidence_invalid",
                    "Interrupted Compose recreate evidence escaped its project scope.",
                )
            if name == canonical_name:
                canonical_count += 1
                continue
            if not temporary_name.fullmatch(name) or running:
                raise BridgeError(
                    "compose_recreate_evidence_invalid",
                    "Interrupted Compose recreate duplicate is unsafe.",
                )
            temporary_ids.append(container_id)
        if canonical_count > 1:
            raise BridgeError(
                "compose_recreate_evidence_invalid",
                "Canonical Compose container identity is ambiguous.",
            )
        for container_id in temporary_ids:
            run_command(
                ["docker", "rm", container_id],
                timeout=30,
                error_code="compose_recreate_cleanup_failed",
                error_message="A stopped Compose recreate duplicate could not be removed.",
            )
            removed_count += 1
    return removed_count


def wait_compose_service_ready(
    compose: Sequence[str],
    service: str,
    *,
    env: dict[str, str],
    timeout_seconds: int = 180,
) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            container_id = _compose_container_id(
                compose,
                service,
                env=env,
            )
            inspected = run_command(
                ["docker", "inspect", container_id],
                timeout=30,
                error_code="slot_runtime_evidence_failed",
                error_message="Release-slot service readiness is unavailable.",
            )
            row = json.loads(inspected.stdout)[0]
            state = row["State"]
            if type(state) is not dict:
                raise KeyError("State")
            if state.get("Running") is True:
                health = state.get("Health")
                if health is None or (
                    type(health) is dict
                    and health.get("Status") == "healthy"
                ):
                    return
                if (
                    type(health) is dict
                    and health.get("Status") == "unhealthy"
                ):
                    raise BridgeError(
                        "slot_runtime_unhealthy",
                        "A release-slot service reported an unhealthy state.",
                    )
            if state.get("Status") in {"dead", "exited", "removing"}:
                raise BridgeError(
                    "slot_runtime_unhealthy",
                    "A release-slot service stopped during convergence.",
                )
        except (IndexError, KeyError, TypeError, json.JSONDecodeError):
            pass
        time.sleep(1)
    raise BridgeError(
        "slot_runtime_unhealthy",
        "A release-slot service did not become ready in time.",
    )


def reconcile_slot_runtime(
    app_dir: Path,
    project_name: str,
    slot_id: str,
    *,
    engine: Any,
    allow_writer_isolation: bool = False,
) -> None:
    writer_fenced = writer_policy_fence_active(app_dir)
    if writer_fenced and not allow_writer_isolation:
        raise BridgeError(
            "maintenance_writer_isolation_active",
            "Database writers cannot be started outside maintenance recovery.",
        )
    with tempfile.TemporaryDirectory(
        prefix="km-vms-slot-reconcile-",
    ) as temporary:
        compose, env, _source, manifest = slot_compose(
            app_dir,
            project_name,
            slot_id,
            engine=engine,
            override_root=Path(temporary),
            with_image_override=True,
        )
        services = [
            service
            for service in ACTIVATION_RUNTIME_SERVICES
            if service in manifest["compose_evidence"]["services"]
        ]
        cleanup_interrupted_compose_recreates(
            app_dir,
            project_name,
            services,
        )
        for service in services:
            start_command = [
                *compose,
                "up",
                "-d",
                "--no-build",
                "--no-deps",
                "--force-recreate",
                service,
            ]
            started = run_command(
                start_command,
                timeout=600,
                error_code="slot_runtime_start_failed",
                error_message="A release-slot service could not be started.",
                env=env,
                check=False,
            )
            if started.returncode == 0:
                try:
                    wait_compose_service_ready(
                        compose,
                        service,
                        env=env,
                    )
                except BridgeError:
                    cleanup_interrupted_compose_recreates(
                        app_dir,
                        project_name,
                        services,
                    )
                    raise
                continue
            recovered_duplicates = cleanup_interrupted_compose_recreates(
                app_dir,
                project_name,
                [service],
            )
            if recovered_duplicates <= 0:
                raise BridgeError(
                    "slot_runtime_start_failed",
                    "A release-slot service could not be started.",
                )
            run_command(
                start_command,
                timeout=600,
                error_code="slot_runtime_start_failed",
                error_message="A release-slot service could not be started after bounded Compose recovery.",
                env=env,
            )
            try:
                wait_compose_service_ready(
                    compose,
                    service,
                    env=env,
                )
            except BridgeError:
                cleanup_interrupted_compose_recreates(
                    app_dir,
                    project_name,
                    services,
                )
                raise
        if writer_fenced:
            # Compose materializes the normal terminal policy.  While the
            # canonical recovery owner is still non-terminal, restore the
            # verified temporary fence immediately after the explicit start.
            set_writer_policy_fence(
                app_dir,
                project_name,
                enabled=True,
            )


def stop_slot_schema_writers(
    app_dir: Path,
    project_name: str,
    slot_id: str,
    *,
    engine: Any,
) -> None:
    # The durable activation journal is already in `quiescing`.  Fence exact
    # Compose-labelled writers before the intentional stop so a daemon restart
    # cannot bring them back ahead of schema recovery.
    set_writer_policy_fence(
        app_dir,
        project_name,
        enabled=True,
    )
    with tempfile.TemporaryDirectory(
        prefix="km-vms-slot-quiesce-",
    ) as temporary:
        compose, env, _source, _manifest = slot_compose(
            app_dir,
            project_name,
            slot_id,
            engine=engine,
            override_root=Path(temporary),
            with_image_override=True,
        )
        run_command(
            [*compose, "stop", "api", "recorder"],
            timeout=180,
            error_code="slot_quiesce_failed",
            error_message="Database writers could not be paused for migration.",
            env=env,
        )
    for service in ("api", "recorder"):
        result = run_command(
            [
                "docker",
                "ps",
                "-q",
                "--filter",
                f"label=com.docker.compose.project={project_name}",
                "--filter",
                f"label=com.docker.compose.service={service}",
            ],
            timeout=30,
            error_code="slot_quiesce_verify_failed",
            error_message="Database-writer isolation could not be verified.",
        )
        if result.stdout.strip():
            raise BridgeError(
                "slot_quiesce_verify_failed",
                "A database writer remained running after isolation.",
            )


def write_activation_progress(
    request_id: str,
    *,
    status: str,
    phase: str,
    current_step: str,
) -> None:
    path_text = str(os.getenv("KM_VMS_UPDATE_PROGRESS_FILE") or "")
    if not path_text:
        return
    path = Path(path_text)
    if not path.is_absolute():
        return
    atomic_write_json(
        path,
        {
            "schema_version": 1,
            "status": status,
            "phase": phase,
            "current_step": current_step,
            "updated_at": utcnow(),
            "request_id": request_id,
            "message": "",
        },
    )


def run_target_schema_preflight(
    app_dir: Path,
    project_name: str,
    target_slot_id: str,
    *,
    engine: Any,
    previous_slot_id: str | None = None,
    terminal_owner: bool = False,
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(
        prefix="km-vms-slot-schema-preflight-",
    ) as temporary:
        compose, env, _source, _manifest = slot_compose(
            app_dir,
            project_name,
            target_slot_id,
            engine=engine,
            override_root=Path(temporary),
            with_image_override=True,
        )
        result = run_command(
            [
                *compose,
                "run",
                "--rm",
                "--no-deps",
                "schema-update",
                "python3",
                "-m",
                "app.services.schema_update_pipeline",
                "--preflight",
                *(["--terminal-owner"] if terminal_owner else []),
            ],
            timeout=900,
            error_code="schema_preflight_failed",
            error_message="Target schema preflight failed before activation.",
            env=env,
            check=False,
        )
        if result.returncode:
            raise BridgeError(
                schema_pipeline_failure_reason(result, "schema_preflight_failed"),
                "Target schema preflight failed before activation.",
            )
    values: dict[str, str] = {}
    for line in result.stdout.splitlines():
        key, separator, value = line.partition("=")
        if separator and key in {
            "schema_migration_required",
            "schema_source_version",
            "schema_target_version",
            "schema_previous_runtime_compatible",
            "schema_preflight",
        }:
            values[key] = value
    try:
        summary = json.loads(values["schema_preflight"])
        source_version = int(values["schema_source_version"])
        target_version = int(values["schema_target_version"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise BridgeError(
            "schema_preflight_evidence_invalid",
            "Target schema preflight returned invalid evidence.",
        ) from exc
    migration_required = values.get("schema_migration_required") == "true"
    compatible = (
        values.get("schema_previous_runtime_compatible") == "true"
    )
    compatibility = (
        summary.get("previous_runtime_compatibility")
        if type(summary) is dict
        else None
    )
    if (
        type(summary) is not dict
        or type(compatibility) is not dict
        or compatibility.get("status")
        != ("compatible" if compatible else "blocked")
        or bool(summary.get("migration_required"))
        is not migration_required
        or summary.get("source_schema_version") != source_version
        or summary.get("target_schema_version") != target_version
        or source_version > target_version
    ):
        raise BridgeError(
            "schema_preflight_evidence_invalid",
            "Target schema preflight returned contradictory evidence.",
        )
    if not compatible:
        raise BridgeError(
            "schema_previous_runtime_incompatible",
            "Automatic application rollback is not compatible with the planned schema path.",
        )
    terminal_schema_owner_id = summary.get("terminal_schema_owner_id")
    if terminal_owner and migration_required and (
        type(terminal_schema_owner_id) is not int or not 0 < terminal_schema_owner_id <= 2**63 - 1
    ):
        raise BridgeError("terminal_schema_owner_invalid", "Schema preflight did not identify a unique active owner.")
    required_protocol = compatibility.get("required_previous_runtime_protocol", 0)
    if type(required_protocol) is not int or required_protocol not in {0, 1}:
        raise BridgeError("schema_preflight_evidence_invalid", "Unknown schema runtime compatibility protocol.")
    if required_protocol:
        if not previous_slot_id:
            raise BridgeError("schema_previous_runtime_protocol_missing", "Previous runtime capability must be verified before database changes.")
        _previous_root, _previous_source, previous_manifest = slot_record(app_dir, previous_slot_id, engine=engine)
        image = previous_manifest.get("image_evidence", {}).get("services", {}).get("api", {}).get("image_id", "")
        if not IMAGE_ID_RE.fullmatch(image):
            raise BridgeError("schema_previous_runtime_protocol_missing", "Previous API image identity is missing.")
        inspected = run_command(
            ["docker", "image", "inspect", image, "--format", '{{ index .Config.Labels "org.km-vms.schema-runtime-compatibility" }}'],
            timeout=30,
            error_code="schema_previous_runtime_protocol_missing",
            error_message="Previous runtime compatibility capability could not be verified.",
        )
        if inspected.stdout.strip() != str(required_protocol):
            raise BridgeError("schema_previous_runtime_protocol_missing", "Install the preparatory runtime before this schema-changing release.")
    compatibility_sha256 = hashlib.sha256(
        json.dumps(
            summary,
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    return {
        "migration_required": migration_required,
        "source_schema_version": source_version,
        "target_schema_version": target_version,
        "compatibility_sha256": compatibility_sha256,
        "terminal_schema_owner_id": terminal_schema_owner_id,
    }


def schema_pipeline_failure_reason(
    result: subprocess.CompletedProcess[str], fallback: str,
) -> str:
    matches = re.findall(
        r"^schema_failure_reason=([a-z][a-z0-9_]{0,79})$",
        result.stderr or "", re.MULTILINE,
    )
    return matches[0] if len(matches) == 1 else fallback


def run_target_schema_migration(
    app_dir: Path,
    project_name: str,
    target_slot_id: str,
    *,
    engine: Any,
) -> None:
    with tempfile.TemporaryDirectory(
        prefix="km-vms-slot-schema-migrate-",
    ) as temporary:
        compose, env, _source, _manifest = slot_compose(
            app_dir,
            project_name,
            target_slot_id,
            engine=engine,
            override_root=Path(temporary),
            with_image_override=True,
        )
        result = run_command(
            [
                *compose,
                "run",
                "--rm",
                "--no-deps",
                "schema-update",
                "python3",
                "-m",
                "app.services.schema_update_pipeline",
                "--migrate",
            ],
            timeout=3600,
            error_code="schema_update_failed",
            error_message="Target database migration did not complete.",
            env=env,
            check=False,
        )
        if result.returncode:
            raise BridgeError(
                schema_pipeline_failure_reason(result, "schema_update_failed"),
                "Target database migration did not complete.",
            )


def schema_mutation_completed(
    app_dir: Path,
    *,
    request_id: str,
    target_commit: str,
) -> bool:
    payload = read_json_object(
        app_dir / "data/update-control/schema-mutation-state.json",
        missing_ok=True,
    )
    if payload is None:
        return False
    return bool(
        payload.get("schema_version") == 1
        and payload.get("request_id") == request_id
        and str(payload.get("target_commit") or "").lower()
        == target_commit
        and payload.get("mutation_started") is True
        and payload.get("state") == "completed"
    )


def _observed_slot_id(engine: Any, app_dir: Path) -> str | None:
    try:
        active = engine.read_active_slot(app_dir)
    except Exception as exc:
        raise BridgeError(
            getattr(exc, "code", "active_pointer_invalid"),
            "Active release pointer is invalid.",
        ) from exc
    return active[0] if active is not None else None


def transition_journal(
    engine: Any,
    app_dir: Path,
    request_id: str,
    phase: str,
    **updates: Any,
) -> dict[str, Any]:
    updates.setdefault("record_pointer", True)
    updates.setdefault(
        "pointer_slot_id",
        _observed_slot_id(engine, app_dir),
    )
    try:
        journal = engine.transition_activation_journal(
            app_dir,
            request_id=request_id,
            phase=phase,
            **updates,
        )
        update_terminal_activation_status(app_dir, journal)
        return journal
    except BridgeError:
        raise
    except Exception as exc:
        raise BridgeError(
            getattr(exc, "code", "activation_journal_invalid"),
            "Activation journal transition failed.",
        ) from exc


def _terminal_schema_request_path(app_dir: Path) -> Path:
    return app_dir / "data/update-control/schema-update-request.json"


def terminal_schema_request(app_dir: Path, request_id: str) -> dict[str, Any] | None:
    """Only the normalized request authored by the trusted host terminal path."""
    value = read_json_object(_terminal_schema_request_path(app_dir), missing_ok=True)
    if value is None or value.get("request_id") != request_id:
        return None
    source = value.get("source")
    if (
        type(value.get("schema_version")) is not int or value["schema_version"] != 1
        or value.get("intent") != "apply_update" or value.get("confirmed") is not True
        or type(value.get("requested_at")) is not str or type(source) is not dict
    ):
        return None
    basic = {"schema_version", "request_id", "intent", "confirmed", "requested_at", "source"}
    if set(value) == basic and set(source) == {"commit", "version"}:
        return value
    actor = value.get("requested_by")
    if (
        set(value) == basic | {"requested_by", "preflight_required", "status_path"}
        and type(actor) is dict and set(actor) == {"user_id", "role"}
        and type(actor["user_id"]) is int and actor["user_id"] > 0 and actor["role"] == "owner"
        and source.get("channel") == "host-terminal"
        and source.get("repo") == release_images.OFFICIAL_REPO
        and value["preflight_required"] is True
        and value["status_path"] == "data/update-control/update-status.json"
    ):
        return value
    return None


def terminal_request_with_owner(request: dict[str, Any], owner_id: int) -> dict[str, Any]:
    if type(owner_id) is not int or not 0 < owner_id <= 2**63 - 1:
        raise BridgeError("terminal_schema_owner_invalid", "A unique active owner is required for the terminal migration.")
    source = request["source"]
    return {
        **request,
        "requested_by": {"user_id": owner_id, "role": "owner"},
        "preflight_required": True,
        "status_path": "data/update-control/update-status.json",
        "source": {
            "version": source["version"], "commit": source["commit"],
            "kind": "trusted_manifest", "channel": "host-terminal",
            "apply_ref": source["commit"], "ref": f"v{source['version']}",
            "repo": release_images.OFFICIAL_REPO, "source_type": "github_tarball",
        },
    }


def _terminal_schema_target_matches(request: dict[str, Any], target: dict[str, Any]) -> bool:
    source = request["source"]
    return source.get("version") == target["version"] and source.get("commit") == target["commit"]


def _terminal_status_path(app_dir: Path) -> Path:
    return app_dir / "data/update-control/update-status.json"


def _terminal_status_bound(payload: dict[str, Any], request: dict[str, Any]) -> bool:
    target = request["source"]
    return (
        payload.get("activation_owner") == "terminal"
        and payload.get("request_id") == request["request_id"]
        and payload.get("expected_commit") == target["commit"]
        and payload.get("target_version") == target["version"]
        and type(payload.get("source")) is dict
        and payload["source"].get("commit") == target["commit"]
    )


@contextmanager
def terminal_activation_admission(
    app_dir: Path, request: dict[str, Any] | None, *, target: dict[str, Any],
):
    """Share the admission lock with web update/restore before claiming status."""
    if request is None:
        yield
        return
    if not _terminal_schema_target_matches(request, target):
        raise BridgeError("terminal_request_target_mismatch", "Terminal request does not match its verified slot.")
    lock = app_dir / "data/maintenance-control/maintenance-admission.lock"
    fd = None
    try:
        lock.parent.mkdir(exist_ok=True)
        if lock.parent.is_symlink() or not lock.parent.is_dir():
            raise OSError("unsafe admission directory")
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("unsafe admission lock")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if fd is not None:
            os.close(fd)
        raise BridgeError("terminal_admission_unavailable", "Maintenance admission is unavailable or busy.") from exc
    try:
        status = read_status(_terminal_status_path(app_dir))
        if status and status[1] in ACTIVE_STATUSES and not _terminal_status_bound(status[2], request):
            raise BridgeError("terminal_admission_busy", "Another update already owns the activation status.")
        web = read_json_object(app_dir / "data/update-control/update-request.json", missing_ok=True) or {}
        restore = read_json_object(app_dir / "data/restore-control/restore-request.json", missing_ok=True) or {}
        if (
            web.get("state") in {"admitted", "claimed"}
            or (web.get("intent") == "apply_update" and web.get("state") is None
                and (status is None or status[0] != web.get("request_id") or status[1] not in TERMINAL_STATUSES))
            or restore.get("state") in {"admitted", "claimed"}
        ):
            raise BridgeError("terminal_admission_busy", "A web update or database restore already owns maintenance.")
        yield
    finally:
        os.close(fd)


def update_terminal_activation_status(
    app_dir: Path, journal: dict[str, Any], *, claim: dict[str, Any] | None = None,
) -> None:
    request = claim if claim is not None else terminal_schema_request(app_dir, journal["request_id"])
    if request is None:
        return
    target = journal["target"]
    if not _terminal_schema_target_matches(request, target):
        raise BridgeError("terminal_request_target_mismatch", "Terminal request does not match its verified slot.")
    path = _terminal_status_path(app_dir)
    if claim is None:
        prior = read_status(path)
        if prior is None or not _terminal_status_bound(prior[2], request):
            return
    phase = journal["phase"]
    status = {
        "target_prepared": "preparing", "quiescing": "preparing",
        "schema_preparing": "preparing", "activating": "activating",
        "verifying_target": "reconnecting", "committing_target": "reconnecting",
        "rolling_back": "rolling_back", "completed": "completed",
        "failed_rolled_back": "failed_rolled_back", "blocked": "blocked",
    }[phase]
    finished = status in TERMINAL_STATUSES
    success = status == "completed" and journal.get("target_verified") is True
    previous = journal["previous"]["commit"] if status == "failed_rolled_back" else None
    now = journal["updated_at"]
    atomic_write_json(path, {
        "schema_version": 1,
        "activation_owner": "terminal",
        "request_id": request["request_id"],
        "status": status,
        "phase": "completed" if success else phase,
        "current_step": "completed" if success else phase,
        "source": {
            "kind": "github-tarball", "repo": release_images.OFFICIAL_REPO,
            "ref": f"v{target['version']}", "commit": target["commit"], "version": target["version"],
        },
        "target_version": target["version"],
        "expected_commit": target["commit"],
        "installed_commit": target["commit"] if success else previous,
        "commit_verified": success,
        "error": ({"code": journal["failure_category"]} if journal.get("failure_category") else None),
        "started_at": journal["created_at"],
        "updated_at": now,
        "finished_at": now if finished else None,
    })


@contextmanager
def activation_convergence_lease(app_dir: Path):
    """Serialize all owners of the existing activation state machine."""

    control_dir = app_dir / "data/update-control"
    try:
        control_dir.mkdir(parents=True, exist_ok=True)
        lease_path = control_dir / "activation-convergence.lock"
        stream = lease_path.open("a+", encoding="utf-8")
        os.chmod(lease_path, 0o600)
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
    except OSError as exc:
        try:
            stream.close()
        except (NameError, OSError):
            pass
        raise BridgeError(
            "activation_lease_unavailable",
            "Activation convergence lease is unavailable.",
        ) from exc
    try:
        yield
    finally:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        finally:
            stream.close()


def block_activation(
    engine: Any,
    app_dir: Path,
    request_id: str,
    category: str,
    *,
    rollback_trigger: str | None = None,
) -> dict[str, Any]:
    existing = engine.read_activation_journal(app_dir)
    # The first failure is immutable history. A failed recovery must not erase
    # it or make the journal invalid by replacing its bounded cause.
    if existing.get("failure_category"):
        category = existing["failure_category"]
    if existing.get("rollback_trigger"):
        rollback_trigger = existing["rollback_trigger"]
    return transition_journal(
        engine,
        app_dir,
        request_id,
        "blocked",
        failure_category=category,
        rollback_trigger=rollback_trigger,
    )


# Executed in the immutable PREVIOUS API image, against its actual reader/writer
# contract. A read-only transaction plus the existing schema advisory lock keeps
# this a proof, never a repair or a schema downgrade. No target request is edited.
ROLLBACK_DATABASE_PROBE = r'''
import json, sys
from sqlalchemy import inspect, text
from sqlalchemy.orm import Session
from app.db.session import engine
from app.models.schema_version import SchemaVersionState
from app.services.schema_migrations import validate_current_target_schema
from app.services.schema_versioning import schema_version_status
from app.services import schema_update_control as control

binding = json.loads(sys.argv[1])
with engine.connect() as connection:
    with Session(connection) as db:
        db.execute(text('SET TRANSACTION READ ONLY'))
        db.execute(text("SET LOCAL statement_timeout = '10s'"))
        if db.execute(text('SELECT pg_try_advisory_lock(660128)')).scalar_one() is not True:
            raise RuntimeError('rollback_schema_operation_still_active')
        try:
            state = db.get(SchemaVersionState, 'current')
            if state is None or schema_version_status(db).get('status') != 'current':
                raise RuntimeError('rollback_schema_state_unverified')
            validate_current_target_schema(db)
            actual = state.schema_version
            if actual not in {binding['schema']['source_version'], binding['schema']['target_version']}:
                raise RuntimeError('rollback_schema_lineage_unverified')
            if actual > control.TARGET_SCHEMA_VERSION:
                # Signed completed DDL/history/control certificate, not a mere
                # additive-column guess or the mutable mutation-state marker.
                control.validate_exact_target_noop(db)
                mode = 'verified_forward_compatible'
            else:
                exact, shape = control.target_shape_is_exact(db)
                if not exact or actual != control.TARGET_SCHEMA_VERSION:
                    raise RuntimeError('rollback_schema_shape_unverified')
                control.validate_released_source_history(db, source_schema_version=actual, allow_target_rows=False)
                tables = set(inspect(connection).get_table_names())
                if bool(tables & {'schema_migration_control','schema_migration_attempts'}) and not {'schema_migration_control','schema_migration_attempts'} <= tables:
                    raise RuntimeError('rollback_control_partial')
                rows = db.execute(text('SELECT * FROM schema_migration_control')).mappings().all() if 'schema_migration_control' in tables else []
                attempts = db.execute(text('SELECT status FROM schema_migration_attempts')).scalars().all() if 'schema_migration_attempts' in tables else []
                if any(status == 'started' for status in attempts):
                    raise RuntimeError('rollback_migration_incomplete')
                if not rows or (len(rows) == 1 and rows[0]['state'] == 'completed'):
                    control.validate_exact_target_noop(db)
                else:
                    if len(rows) != 1:
                        raise RuntimeError('rollback_control_unverified')
                    row = rows[0]
                    if (row['id'] != 'current' or row['state'] != 'failed'
                        or row['request_id'] != binding['request_id']
                        or row['target_commit'] != binding['target']['commit']
                        or row['installed_commit'] != binding['previous']['commit']
                        or row['source_schema_version'] != actual
                        or row['source_shape_fingerprint'] != shape):
                        raise RuntimeError('rollback_control_binding_unverified')
                    receipts = [control.read_signed(path, required=False) for path in
                                (control.GATE_RECEIPT_PATH, control.RECOVERY_RECEIPT_PATH, control.PREPARATION_RECEIPT_PATH)]
                    verified = False
                    for receipt in receipts:
                        if receipt is None:
                            continue
                        if (receipt.get('request_id') != row['request_id']
                            or receipt.get('target_commit') != row['target_commit']
                            or receipt.get('registry_fingerprint') != row['registry_fingerprint']
                            or receipt.get('plan_fingerprint') != row['plan_fingerprint']
                            or receipt.get('fencing_generation') != row['fencing_generation']):
                            raise RuntimeError('rollback_receipt_binding_unverified')
                        evidence = receipt.get('details', {}).get('retry_evidence', {})
                        if receipt.get('retryable') is True and control.classify_retry(receipt.get('error_code'), evidence).retryable:
                            verified = True
                    if not verified:
                        raise RuntimeError('rollback_transaction_unverified')
                mode = 'verified_original_schema'
            print(json.dumps({'request_id': binding['request_id'], 'previous_commit': binding['previous']['commit'], 'schema_version': actual, 'mode': mode}, sort_keys=True))
        finally:
            db.rollback()
            control.release_schema_lock(db)
'''


def verify_rollback_database(
    engine: Any, app_dir: Path, project_name: str, journal: dict[str, Any],
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="km-vms-rollback-db-proof-") as temporary:
        compose, env, _source, _manifest = slot_compose(
            app_dir, project_name, journal["previous"]["slot_id"],
            engine=engine, override_root=Path(temporary), with_image_override=True,
        )
        result = run_command(
            [*compose, "run", "--rm", "--no-deps", "schema-update", "python3", "-B", "-c",
             ROLLBACK_DATABASE_PROBE, json.dumps({k: journal[k] for k in ("request_id", "previous", "target", "schema")})],
            timeout=180, env=env, check=False,
            error_code="rollback_database_unverified",
            error_message="Previous database contract could not be verified; use verified database recovery before retrying.",
        )
    try:
        proof = json.loads(result.stdout.strip()) if result.returncode == 0 else None
    except (TypeError, ValueError):
        proof = None
    if (type(proof) is not dict or proof.get("request_id") != journal["request_id"]
        or proof.get("previous_commit") != journal["previous"]["commit"]
        or type(proof.get("schema_version")) is not int
        or proof.get("mode") not in {"verified_original_schema", "verified_forward_compatible"}):
        raise BridgeError("rollback_database_unverified", "Database state is not safe for automatic rollback; restore a verified backup or complete database recovery, then retry recovery.")
    return proof


def previous_runtime_ready(engine: Any, app_dir: Path, project_name: str, previous: dict[str, Any]) -> bool:
    try:
        observed = capture_slot_runtime_binding(app_dir, project_name, previous["slot_id"], engine=engine,
                                               require_http=True, require_helper_image=True)
    except BridgeError:
        return False
    if observed != previous:
        raise BridgeError("slot_runtime_evidence_mismatch", "Previous deployment configuration differs from captured evidence; verify configuration before recovery.")
    return True


def rollback_activation(
    engine: Any,
    app_dir: Path,
    project_name: str,
    journal: dict[str, Any],
    *,
    trigger: str,
) -> dict[str, Any]:
    request_id = journal["request_id"]
    previous = journal["previous"]
    target = journal["target"]
    observed = _observed_slot_id(engine, app_dir)
    if observed not in {target["slot_id"], previous["slot_id"]}:
        return block_activation(
            engine,
            app_dir,
            request_id,
            "rollback_pointer_conflict",
            rollback_trigger=trigger,
        )
    try:
        verify_rollback_database(engine, app_dir, project_name, journal)
    except BridgeError:
        return block_activation(engine, app_dir, request_id, "rollback_database_unverified", rollback_trigger=trigger)
    try:
        ready = observed == previous["slot_id"] and previous_runtime_ready(engine, app_dir, project_name, previous)
    except BridgeError:
        return block_activation(engine, app_dir, request_id, "rollback_configuration_unverified", rollback_trigger=trigger)
    transition_journal(engine, app_dir, request_id, "rolling_back",
                       rollback_trigger=trigger, rollback_database_verified=True)
    write_activation_progress(
        request_id,
        status="rolling_back",
        phase="rolling_back",
        current_step="health_check",
    )
    try:
        if observed != previous["slot_id"]:
            engine.atomic_switch_pointer(
                app_dir,
                previous["slot_id"],
            )
        transition_journal(
            engine,
            app_dir,
            request_id,
            "rolling_back",
            rollback_trigger=trigger,
        )
        if not ready:
            reconcile_slot_runtime(app_dir, project_name, previous["slot_id"], engine=engine, allow_writer_isolation=True)
            verify_slot_runtime(app_dir, project_name, previous, engine=engine, require_helper_image=True)
        terminal = transition_journal(
            engine,
            app_dir,
            request_id,
            "failed_rolled_back",
            previous_verified=True,
            rollback_trigger=trigger,
            failure_category=engine.read_activation_journal(app_dir).get("failure_category") or trigger,
        )
        set_writer_policy_fence(
            app_dir,
            project_name,
            enabled=False,
        )
        engine.publish_installed_slot_projection(
            app_dir,
            binding=previous,
        )
        attempt_terminal_release_cleanup(
            engine,
            app_dir,
            project_name,
            terminal,
        )
        return terminal
    except Exception as exc:
        failure_cause = str(
            getattr(exc, "code", "rollback_verification_failed")
        )
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,79}", failure_cause):
            failure_cause = "unclassified"
        failure_code = "rollback_verification_failed"
        print(
            f"rollback_failure={failure_code} "
            f"rollback_failure_cause={failure_cause}",
            file=sys.stderr,
            flush=True,
        )
        return block_activation(
            engine,
            app_dir,
            request_id,
            failure_code,
            rollback_trigger=trigger,
        )


def block_after_restoring_previous(
    engine: Any,
    app_dir: Path,
    project_name: str,
    journal: dict[str, Any],
    category: str,
) -> dict[str, Any]:
    # One rollback owner for failures before and after pointer switching. It
    # verifies the real database before restarting any previous writer.
    return rollback_activation(engine, app_dir, project_name, journal, trigger=category)


def cleanup_unprotected_slot_images(
    project_name: str,
    protected_slot_ids: set[str],
) -> list[str]:
    project_name = require_project_name(project_name)
    protected = {
        slot_id.lower()
        for slot_id in protected_slot_ids
        if SLOT_ID_RE.fullmatch(str(slot_id))
    }
    if len(protected) != len(protected_slot_ids):
        raise BridgeError(
            "slot_cleanup_evidence_invalid",
            "Protected release-slot cleanup evidence is invalid.",
        )
    listed = run_command(
        [
            "docker",
            "image",
            "ls",
            "--format",
            "{{.Repository}}:{{.Tag}}",
        ],
        timeout=60,
        error_code="slot_image_cleanup_failed",
        error_message="Product-owned release-slot image aliases could not be listed.",
    )
    alias_repository_prefix = f"km-vms-{project_name}-slot-"
    release_repositories = {
        f"{project_name}-api",
        f"{project_name}-recorder",
        f"{project_name}-web",
        f"km-vms-{project_name}-update-control",
        f"km-vms-{project_name}-update-helper",
    }
    candidates: set[str] = set()
    for raw_ref in listed.stdout.splitlines():
        image_ref = raw_ref.strip()
        repository, separator, tag = image_ref.rpartition(":")
        if (
            separator != ":"
            or not SLOT_ID_RE.fullmatch(tag)
        ):
            continue
        product_owned = repository in release_repositories
        if repository.startswith(alias_repository_prefix):
            service = repository[len(alias_repository_prefix) :]
            product_owned = bool(
                re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", service)
            )
        if not product_owned:
            continue
        if tag.lower() not in protected:
            candidates.add(image_ref)

    removed: list[str] = []
    failed: list[str] = []
    for image_ref in sorted(candidates):
        result = run_command(
            ["docker", "image", "rm", image_ref],
            timeout=60,
            error_code="slot_image_cleanup_failed",
            error_message="A product-owned release-slot image alias could not be removed.",
            check=False,
        )
        if result.returncode == 0:
            removed.append(image_ref)
        else:
            failed.append(image_ref)
    if failed:
        raise BridgeError(
            "slot_image_cleanup_failed",
            "One or more product-owned release-slot image aliases could not be removed.",
        )
    return removed


def cleanup_terminal_release_artifacts(
    engine: Any,
    app_dir: Path,
    project_name: str,
    journal: dict[str, Any],
) -> dict[str, Any]:
    if journal.get("phase") not in {
        "completed",
        "failed_rolled_back",
    }:
        raise BridgeError(
            "slot_cleanup_terminal_evidence_required",
            "Release-slot cleanup requires a verified terminal activation.",
        )
    removed_slots = engine.cleanup_unprotected_slots(
        app_dir,
        retain_slot_ids=set(),
        maximum_unprotected=0,
        terminal_evidence=True,
    )
    protected = engine.protected_slot_ids(app_dir)
    removed_images = cleanup_unprotected_slot_images(
        project_name,
        protected,
    )
    staging_removed = engine.cleanup_request_staging(
        app_dir,
        request_id=journal["request_id"],
        terminal_evidence=True,
    )
    return {
        "removed_slots": removed_slots,
        "removed_image_refs": removed_images,
        "request_staging_removed": staging_removed,
    }


def attempt_terminal_release_cleanup(
    engine: Any,
    app_dir: Path,
    project_name: str,
    journal: dict[str, Any],
) -> None:
    try:
        cleanup_terminal_release_artifacts(
            engine,
            app_dir,
            project_name,
            journal,
        )
    except Exception as exc:
        print(
            "WARNING [terminal_release_cleanup_deferred]: "
            f"{exc}",
            file=sys.stderr,
        )


def schedule_target_helper_handoff(
    engine: Any,
    app_dir: Path,
    project_name: str,
    request_id: str,
    target_slot_id: str,
) -> None:
    _root, source_dir, manifest = slot_record(
        app_dir,
        target_slot_id,
        engine=engine,
    )
    helper = manifest["image_evidence"]["services"].get(
        "update-helper"
    )
    if type(helper) is not dict:
        raise BridgeError(
            "helper_handoff_evidence_missing",
            "Prepared target helper evidence is unavailable.",
        )
    helper_image = str(helper.get("immutable_image_ref") or "")
    expected_image_id = str(helper.get("image_id") or "").lower()
    if (
        not helper_image
        or not IMAGE_ID_RE.fullmatch(expected_image_id)
    ):
        raise BridgeError(
            "helper_handoff_evidence_missing",
            "Prepared target helper evidence is invalid.",
        )
    bridge_script = (
        source_dir / "scripts/km-vms-update-helper-bridge.py"
    )
    schedule_refresh(
        app_dir=app_dir,
        project_name=project_name,
        helper_image=helper_image,
        request_id=request_id,
        expected_image_id=expected_image_id,
        timeout_seconds=DEFAULT_TIMEOUT_SECONDS,
        bridge_script=bridge_script,
        target_slot=target_slot_id,
    )


def converge_activation(
    engine: Any,
    app_dir: Path,
    project_name: str,
    request_id: str,
    *,
    terminal_owner: bool = False,
) -> dict[str, Any]:
    for _iteration in range(16):
        try:
            journal = engine.read_activation_journal(app_dir)
        except Exception as exc:
            raise BridgeError(
                getattr(exc, "code", "activation_journal_invalid"),
                "Activation journal is unavailable or invalid.",
            ) from exc
        if journal["request_id"] != request_id:
            raise BridgeError(
                "activation_request_conflict",
                "Activation journal belongs to another request.",
            )
        phase = journal["phase"]
        if phase in {"completed", "failed_rolled_back"}:
            set_writer_policy_fence(
                app_dir,
                project_name,
                enabled=False,
            )
            selected = (
                journal["target"]
                if phase == "completed"
                else journal["previous"]
            )
            engine.publish_installed_slot_projection(
                app_dir,
                binding=selected,
            )
            return journal
        if phase == "blocked":
            return rollback_activation(
                engine, app_dir, project_name, journal,
                trigger=journal.get("rollback_trigger") or journal["failure_category"],
            )
        previous = journal["previous"]
        target = journal["target"]
        schema = journal["schema"]
        observed = _observed_slot_id(engine, app_dir)

        if phase == "target_prepared":
            if observed not in {None, previous["slot_id"]}:
                return block_activation(
                    engine,
                    app_dir,
                    request_id,
                    "activation_pointer_conflict",
                )
            if schema["migration_required"]:
                transition_journal(
                    engine,
                    app_dir,
                    request_id,
                    "quiescing",
                )
            else:
                transition_journal(
                    engine,
                    app_dir,
                    request_id,
                    "activating",
                )
            continue

        if phase == "quiescing":
            if not schema["migration_required"]:
                return block_activation(
                    engine,
                    app_dir,
                    request_id,
                    "schema_journal_conflict",
                )
            try:
                stop_slot_schema_writers(
                    app_dir,
                    project_name,
                    previous["slot_id"],
                    engine=engine,
                )
                transition_journal(
                    engine,
                    app_dir,
                    request_id,
                    "schema_preparing",
                    migration_invoked=True,
                )
            except BridgeError:
                return block_after_restoring_previous(
                    engine,
                    app_dir,
                    project_name,
                    journal,
                    "slot_quiesce_failed",
                )
            try:
                run_target_schema_migration(
                    app_dir,
                    project_name,
                    target["slot_id"],
                    engine=engine,
                )
            except BridgeError as exc:
                if not schema_mutation_completed(
                    app_dir,
                    request_id=request_id,
                    target_commit=target["commit"],
                ):
                    return block_after_restoring_previous(
                        engine,
                        app_dir,
                        project_name,
                        journal,
                        exc.code,
                    )
            if not schema_mutation_completed(
                app_dir,
                request_id=request_id,
                target_commit=target["commit"],
            ):
                return block_after_restoring_previous(
                    engine,
                    app_dir,
                    project_name,
                    journal,
                    "schema_evidence_missing",
                )
            transition_journal(
                engine,
                app_dir,
                request_id,
                "schema_preparing",
                migration_invoked=True,
                migration_completed=True,
            )
            continue

        if phase == "schema_preparing":
            if not schema["migration_required"]:
                return block_activation(
                    engine,
                    app_dir,
                    request_id,
                    "schema_journal_conflict",
                )
            if schema["migration_completed"] or schema_mutation_completed(
                app_dir,
                request_id=request_id,
                target_commit=target["commit"],
            ):
                transition_journal(
                    engine,
                    app_dir,
                    request_id,
                    "schema_preparing",
                    migration_invoked=True,
                    migration_completed=True,
                )
                transition_journal(
                    engine,
                    app_dir,
                    request_id,
                    "activating",
                )
                continue
            return block_after_restoring_previous(
                engine,
                app_dir,
                project_name,
                journal,
                (
                    "schema_migration_interrupted"
                    if schema["migration_invoked"]
                    else "schema_journal_conflict"
                ),
            )

        if phase == "activating":
            if schema["migration_required"] and not schema[
                "migration_completed"
            ]:
                return block_activation(
                    engine,
                    app_dir,
                    request_id,
                    "schema_evidence_missing",
                )
            if observed not in {
                None,
                previous["slot_id"],
                target["slot_id"],
            }:
                return block_activation(
                    engine,
                    app_dir,
                    request_id,
                    "activation_pointer_conflict",
                )
            write_activation_progress(
                request_id,
                status="activating",
                phase="activating",
                current_step="applying",
            )
            if observed != target["slot_id"]:
                try:
                    engine.atomic_switch_pointer(
                        app_dir,
                        target["slot_id"],
                    )
                except Exception:
                    try:
                        observed_after_switch = _observed_slot_id(
                            engine,
                            app_dir,
                        )
                    except BridgeError:
                        return block_activation(
                            engine,
                            app_dir,
                            request_id,
                            "active_pointer_switch_failed",
                        )
                    if observed_after_switch == target["slot_id"]:
                        transition_journal(
                            engine,
                            app_dir,
                            request_id,
                            "verifying_target",
                        )
                        continue
                    if observed_after_switch in {
                        None,
                        previous["slot_id"],
                    }:
                        return block_after_restoring_previous(
                            engine,
                            app_dir,
                            project_name,
                            journal,
                            "active_pointer_switch_failed",
                        )
                    return block_activation(
                        engine,
                        app_dir,
                        request_id,
                        "activation_pointer_conflict",
                    )
            transition_journal(
                engine,
                app_dir,
                request_id,
                "verifying_target",
            )
            continue

        if phase == "verifying_target":
            if observed != target["slot_id"]:
                return block_activation(
                    engine,
                    app_dir,
                    request_id,
                    "target_pointer_mismatch",
                )
            write_activation_progress(
                request_id,
                status="reconnecting",
                phase="verifying_target",
                current_step="health_check",
            )
            try:
                reconcile_slot_runtime(
                    app_dir,
                    project_name,
                    target["slot_id"],
                    engine=engine,
                    allow_writer_isolation=True,
                )
                verify_slot_runtime(
                    app_dir,
                    project_name,
                    target,
                    engine=engine,
                )
            except BridgeError as exc:
                trigger = (
                    "target_identity_mismatch"
                    if "identity" in exc.code
                    or "evidence_mismatch" in exc.code
                    else "target_health_failed"
                )
                return rollback_activation(
                    engine,
                    app_dir,
                    project_name,
                    journal,
                    trigger=trigger,
                )
            transition_journal(
                engine,
                app_dir,
                request_id,
                "committing_target",
                target_verified=True,
            )
            continue

        if phase == "committing_target":
            try:
                verify_slot_runtime(
                    app_dir,
                    project_name,
                    target,
                    engine=engine,
                )
            except BridgeError as exc:
                trigger = (
                    "target_identity_mismatch"
                    if "identity" in exc.code
                    or "evidence_mismatch" in exc.code
                    else "target_health_failed"
                )
                return rollback_activation(
                    engine,
                    app_dir,
                    project_name,
                    journal,
                    trigger=trigger,
                )
            write_activation_progress(
                request_id,
                status="applying",
                phase="committing_target",
                current_step="commit_verification",
            )
            completed = transition_journal(
                engine,
                app_dir,
                request_id,
                "completed",
                target_verified=True,
            )
            set_writer_policy_fence(
                app_dir,
                project_name,
                enabled=False,
            )
            engine.publish_installed_slot_projection(
                app_dir,
                binding=target,
            )
            try:
                if terminal_owner:
                    _root, _source, manifest = slot_record(
                        app_dir,
                        target["slot_id"],
                        engine=engine,
                    )
                    helper = manifest["image_evidence"]["services"].get(
                        "update-helper"
                    )
                    if type(helper) is not dict:
                        raise BridgeError(
                            "helper_handoff_evidence_missing",
                            "Prepared target helper evidence is unavailable.",
                        )
                    helper_image = str(
                        helper.get("immutable_image_ref") or ""
                    )
                    helper_image_id = str(
                        helper.get("image_id") or ""
                    ).lower()
                    if (
                        not helper_image
                        or not IMAGE_ID_RE.fullmatch(helper_image_id)
                    ):
                        raise BridgeError(
                            "helper_handoff_evidence_missing",
                            "Prepared target helper evidence is invalid.",
                        )
                    recreate_and_verify_helper(
                        app_dir=app_dir,
                        project_name=project_name,
                        helper_image=helper_image,
                        expected_image_id=helper_image_id,
                        target_slot=target["slot_id"],
                        engine=engine,
                    )
                else:
                    schedule_target_helper_handoff(
                        engine,
                        app_dir,
                        project_name,
                        request_id,
                        target["slot_id"],
                    )
            except BridgeError as exc:
                # The target release is already healthy and committed. A
                # post-terminal helper-image refresh is retryable operational
                # work, not a reason to roll back a verified product runtime.
                print(
                    "WARNING [helper_handoff_deferred]: "
                    f"{exc}",
                    file=sys.stderr,
                )
            attempt_terminal_release_cleanup(
                engine,
                app_dir,
                project_name,
                completed,
            )
            return completed

        if phase == "rolling_back":
            trigger = str(
                journal.get("rollback_trigger")
                or "target_health_failed"
            )
            return rollback_activation(
                engine,
                app_dir,
                project_name,
                journal,
                trigger=trigger,
            )

        return block_activation(
            engine,
            app_dir,
            request_id,
            "activation_phase_invalid",
        )
    return block_activation(
        engine,
        app_dir,
        request_id,
        "activation_retry_exhausted",
    )


def _activate_or_resume(args: argparse.Namespace) -> int:
    app_dir = require_app_dir(args.app_dir)
    project_name = resolve_stable_project_name(
        app_dir,
        str(args.project_name or "").strip() or None,
    )
    request_id = require_request_id(args.request_id)
    terminal_request = (
        terminal_schema_request(app_dir, request_id)
        if getattr(args, "terminal", False) else None
    )
    engine = load_slot_engine(bridge_source_root())
    try:
        journal = engine.read_activation_journal(
            app_dir,
            missing_ok=True,
        )
    except Exception as exc:
        raise BridgeError(
            getattr(exc, "code", "activation_journal_invalid"),
            "Activation journal is unavailable or invalid.",
        ) from exc
    supplied_previous_raw = str(
        getattr(args, "previous_slot", None) or ""
    )
    supplied_target_raw = str(
        getattr(args, "target_slot", None) or ""
    )
    try:
        supplied_previous = (
            engine.require_slot_id(supplied_previous_raw)
            if supplied_previous_raw
            else ""
        )
        supplied_target = (
            engine.require_slot_id(supplied_target_raw, target=True)
            if supplied_target_raw
            else ""
        )
    except Exception as exc:
        raise BridgeError(
            getattr(exc, "code", "activation_slot_invalid"),
            "Prepared activation slot identity is invalid.",
        ) from exc
    starting_new = journal is None or (
        journal["phase"] in {"completed", "failed_rolled_back"}
        and journal["request_id"] != request_id
    )
    if starting_new:
        previous_slot_id = supplied_previous
        target_slot_id = supplied_target
        if not previous_slot_id or not target_slot_id:
            raise BridgeError(
                "activation_slots_missing",
                "Prepared previous and target slots are required.",
            )
        expected_commit = str(
            getattr(args, "target_commit", None) or ""
        ).lower()
        expected_version = str(
            getattr(args, "target_version", None) or ""
        )
        if (
            not COMMIT_SHA_RE.fullmatch(expected_commit)
            or not expected_version
        ):
            raise BridgeError(
                "activation_target_identity_mismatch",
                "Prepared target does not match the admitted release.",
            )
        try:
            active = engine.read_active_slot(app_dir)
            if active is None or active[0] != previous_slot_id:
                raise BridgeError(
                    "activation_previous_binding_mismatch",
                    "Prepared previous slot is not the active runtime.",
                )
            target = capture_slot_deployment_binding(
                app_dir,
                project_name,
                target_slot_id,
                engine=engine,
            )
            if (
                target["commit"] != expected_commit
                or target["version"] != expected_version
            ):
                raise BridgeError(
                    "activation_target_identity_mismatch",
                    "Prepared target does not match the admitted release.",
                )
        except BridgeError:
            raise
        except Exception as exc:
            raise BridgeError(
                getattr(exc, "code", "activation_slot_binding_invalid"),
                "Prepared activation slot binding is invalid.",
            ) from exc
        previous = capture_slot_runtime_binding(
            app_dir,
            project_name,
            previous_slot_id,
            engine=engine,
            require_http=True,
            require_helper_image=True,
        )
        write_activation_progress(request_id, status="preparing", phase="schema_preflight", current_step="preflight")
        schema = run_target_schema_preflight(
            app_dir,
            project_name,
            target_slot_id,
            engine=engine,
            previous_slot_id=previous_slot_id,
            terminal_owner=terminal_request is not None,
        )
        write_activation_progress(
            request_id,
            status="preparing",
            phase="target_prepared",
            current_step="preflight",
        )
        try:
            active_after = engine.read_active_slot(app_dir)
            target_after = capture_slot_deployment_binding(
                app_dir,
                project_name,
                target_slot_id,
                engine=engine,
            )
            if (
                active_after is None
                or active_after[0] != previous_slot_id
                or target_after != target
            ):
                raise BridgeError(
                    "activation_slot_binding_changed",
                    "Release-slot binding changed during schema preflight.",
                )
            previous_after = capture_slot_runtime_binding(
                app_dir,
                project_name,
                previous_slot_id,
                engine=engine,
                require_http=True,
                require_helper_image=True,
            )
            if previous_after != previous:
                raise BridgeError(
                    "activation_slot_binding_changed",
                    "Active runtime binding changed during schema preflight.",
                )
            with terminal_activation_admission(app_dir, terminal_request, target=target):
                if terminal_request is not None and schema["migration_required"]:
                    terminal_request = terminal_request_with_owner(
                        terminal_request, schema["terminal_schema_owner_id"],
                    )
                    atomic_write_json(_terminal_schema_request_path(app_dir), terminal_request)
                journal = engine.initialize_activation_journal(
                    app_dir,
                    request_id=request_id,
                    previous=previous,
                    target=target,
                    compatibility_sha256=schema["compatibility_sha256"],
                    source_schema_version=schema["source_schema_version"],
                    target_schema_version=schema["target_schema_version"],
                    migration_required=schema["migration_required"],
                )
                if terminal_request is not None:
                    update_terminal_activation_status(app_dir, journal, claim=terminal_request)
        except BridgeError:
            raise
        except Exception as exc:
            raise BridgeError(
                getattr(exc, "code", "activation_journal_invalid"),
                "Prepared activation could not be journaled safely.",
            ) from exc
    elif journal["request_id"] != request_id:
        raise BridgeError(
            "activation_request_conflict",
            "Activation journal belongs to another request.",
        )
    elif supplied_previous or supplied_target:
        if (
            supplied_previous != journal["previous"]["slot_id"]
            or supplied_target != journal["target"]["slot_id"]
            or str(getattr(args, "target_commit", None) or "").lower()
            != journal["target"]["commit"]
            or str(getattr(args, "target_version", None) or "")
            != journal["target"]["version"]
        ):
            raise BridgeError(
                "activation_journal_conflict",
                "Activation resume arguments contradict its journal.",
            )
    if not starting_new and terminal_request is not None:
        with terminal_activation_admission(app_dir, terminal_request, target=journal["target"]):
            update_terminal_activation_status(app_dir, journal, claim=terminal_request)
    result = converge_activation(
        engine,
        app_dir,
        project_name,
        request_id,
        terminal_owner=bool(getattr(args, "terminal", False)),
    )
    print(
        json.dumps(
            {
                "activation": result["phase"],
                "request_id": request_id,
                "previous_slot": result["previous"]["slot_id"],
                "target_slot": result["target"]["slot_id"],
                "failure_category": result["failure_category"],
            },
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    return 0


def activate_or_resume(args: argparse.Namespace) -> int:
    app_dir = require_app_dir(args.app_dir)
    with activation_convergence_lease(app_dir):
        return _activate_or_resume(args)


def _target_image_manifest(source: Path, commit: str, version: str, token: str):
    try:
        if release_images.requires_prebuilt(source):
            return release_images.read_published_manifest(source, commit=commit, version=version, token=token)
    except release_images.ImageDeliveryError as exc:
        raise BridgeError(exc.code, str(exc)) from exc
    except OSError as exc:
        raise BridgeError("slot_release_images_invalid", "The target release-image policy is not readable.") from exc
    return None


def _build_legacy_target_images(compose, env, refs, request_id: str) -> None:
    write_activation_progress(request_id, status="staging", phase="building_images", current_step="preflight")
    run_command(
        [*compose, "build", *TARGET_BUILD_SERVICES], timeout=3600, env=env,
        error_code="slot_target_build_failed", error_message="Trusted target images could not be built before activation.",
    )
    nginx_ref = refs.get("nginx")
    if not nginx_ref:
        raise BridgeError("slot_image_evidence_missing", "Trusted target Nginx image plan is incomplete.")
    nginx_present = run_command(
        ["docker", "image", "inspect", "--format", "{{.Id}}", nginx_ref], timeout=30, check=False,
        error_code="slot_target_pull_failed", error_message="Trusted target Nginx image could not be inspected.",
    )
    if nginx_present.returncode != 0:
        write_activation_progress(request_id, status="staging", phase="pulling_images", current_step="preflight")
        run_command(
            [*compose, "pull", "nginx"], timeout=600, env=env,
            error_code="slot_target_pull_failed", error_message="Trusted target Nginx image could not be prepared.",
        )


def prepare_trusted_target_slot(args: argparse.Namespace) -> int:
    """Prepare and finalize a trusted target without changing the active pointer."""

    app_dir = require_app_dir(args.app_dir)
    source_input = Path(args.target_source_dir)
    try:
        source_input.lstat()
        target_source_dir = source_input.resolve(strict=True)
    except OSError as exc:
        raise BridgeError(
            "target_source_invalid",
            "The staged target source is unavailable.",
        ) from exc
    if source_input.is_symlink() or not target_source_dir.is_dir():
        raise BridgeError(
            "target_source_invalid",
            "The staged target source is unsafe.",
        )
    request_id = require_request_id(args.request_id)
    release_token = os.environ.pop("KM_VMS_RELEASE_IMAGES_TOKEN", "")
    trusted_commit = str(args.trusted_commit or "").lower()
    declared_version = str(args.declared_version or "")
    project_name = resolve_stable_project_name(
        app_dir,
        str(args.project_name or "").strip() or None,
    )
    if not COMMIT_SHA_RE.fullmatch(trusted_commit):
        raise BridgeError(
            "target_commit_invalid",
            "Trusted target commit must be exact 40-hex.",
        )
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,79}", declared_version):
        raise BridgeError(
            "target_version_invalid",
            "Trusted target version is invalid.",
        )
    slot_tool = target_source_dir / "scripts/km-vms-release-slots.py"
    if slot_tool.is_symlink() or not slot_tool.is_file():
        raise BridgeError(
            "slot_engine_missing",
            "Trusted target release has no release-slot engine.",
        )
    inspect_payload = _parse_command_json(
        run_command(
            [
                "python3",
                str(slot_tool),
                "inspect",
                "--app-dir",
                str(app_dir),
            ],
            timeout=30,
            error_code="slot_layout_prepare_failed",
            error_message="Stable release-slot layout could not be prepared.",
        ),
        error_code="slot_layout_prepare_failed",
        error_message="Stable release-slot layout returned invalid evidence.",
    )
    if inspect_payload.get("activation_cli_enabled") is not True:
        raise BridgeError(
            "slot_activation_unavailable",
            "Trusted target release does not provide the Stage C activation engine.",
        )
    write_activation_progress(request_id, status="staging", phase="staging_source", current_step="preflight")
    stage_payload = _parse_command_json(
        run_command(
            [
                "python3",
                str(slot_tool),
                "stage-target",
                "--app-dir",
                str(app_dir),
                "--source-dir",
                str(target_source_dir),
                "--request-id",
                request_id,
                "--trusted-commit",
                trusted_commit,
                "--declared-version",
                declared_version,
            ],
            timeout=300,
            error_code="slot_target_stage_failed",
            error_message="Trusted target source could not be materialized.",
        ),
        error_code="slot_target_stage_failed",
        error_message="Trusted target source returned invalid staging evidence.",
    )
    slot_id = str(stage_payload.get("slot_id") or "")
    if slot_id != f"release-{trusted_commit}":
        raise BridgeError(
            "slot_target_stage_failed",
            "Trusted target slot identity is contradictory.",
        )
    if stage_payload.get("status") == "reused":
        manifest = stage_payload.get("manifest")
        if type(manifest) is not dict:
            raise BridgeError(
                "slot_target_stage_failed",
                "Reused target slot returned no immutable manifest.",
            )
        image_evidence = manifest.get("image_evidence", {})
        verify_immutable_images(image_evidence)
        published = _target_image_manifest(target_source_dir, trusted_commit, declared_version, release_token)
        if published is not None:
            try:
                release_images.verify_cached_evidence(published, image_evidence, run_command)
            except release_images.ImageDeliveryError as exc:
                raise BridgeError(exc.code, str(exc)) from exc
        print("target_slot_prepare=REUSED")
        print(f"target_slot={slot_id}")
        print("activation_enabled=true")
        return 0
    if stage_payload.get("status") != "staged":
        raise BridgeError(
            "slot_target_stage_failed",
            "Trusted target did not reach a staged state.",
        )
    staged_source = Path(str(stage_payload.get("source_path") or ""))
    if not staged_source.is_absolute() or not staged_source.is_dir():
        raise BridgeError(
            "slot_target_stage_failed",
            "Trusted target staged source path is invalid.",
        )

    target_env = os.environ.copy()
    target_env["COMPOSE_PROJECT_NAME"] = project_name
    target_env["KM_VMS_RELEASE_IMAGE_TAG"] = slot_id
    compose = compose_base(
        app_dir,
        project_name,
        source_dir=staged_source,
        include_archive_override=True,
    )
    write_activation_progress(request_id, status="staging", phase="validating_compose", current_step="preflight")
    config = run_command(
        [*compose, "config", "--format", "json"],
        timeout=60,
        error_code="slot_compose_evidence_failed",
        error_message="Trusted target Compose plan could not be validated.",
        env=target_env,
    )
    services = _compose_services(compose, env=target_env)
    if not set(TARGET_EVIDENCE_SERVICES).issubset(services):
        raise BridgeError(
            "slot_compose_evidence_failed",
            "Trusted target Compose plan lacks a required service.",
        )
    image_refs = _compose_image_refs(compose, env=target_env)
    published = _target_image_manifest(staged_source, trusted_commit, declared_version, release_token)
    if published is None:
        _build_legacy_target_images(compose, target_env, image_refs, request_id)
    else:
        write_activation_progress(request_id, status="staging", phase="pulling_images", current_step="preflight")
        try:
            release_images.prepare_images(published, project=project_name, slot_id=slot_id, refs=image_refs, run=run_command)
        except release_images.ImageDeliveryError as exc:
            raise BridgeError(exc.code, str(exc)) from exc
    write_activation_progress(request_id, status="staging", phase="verifying_images", current_step="preflight")
    raw_images: dict[str, Any] = {"schema_version": 1, "services": {}}
    for service in TARGET_EVIDENCE_SERVICES:
        image_ref = image_refs.get(service)
        if not image_ref:
            raise BridgeError(
                "slot_image_evidence_missing",
                "Trusted target image plan is incomplete.",
            )
        if service != "nginx" and not image_ref.endswith(f":{slot_id}"):
            raise BridgeError(
                "slot_image_evidence_failed",
                "A prepared target image used a mutable tag.",
            )
        raw_images["services"][service] = {
            "image_id": _image_id_for_ref(image_ref),
            "source_image_ref": image_ref,
        }
    image_evidence = preserve_slot_images(
        raw_images,
        project_name=project_name,
        slot_id=slot_id,
    )
    archive_attached, archive_digest = _archive_override_evidence(app_dir, project_name)
    plan_digest = _normalized_compose_digest(
        config.stdout,
        app_dir=app_dir,
        source_dir=staged_source,
    )
    compose_evidence = {
        "schema_version": 1,
        "project_name": project_name,
        "project_directory": "source",
        "captured_plan_sha256": plan_digest,
        "slot_plan_sha256": plan_digest,
        "archive_override_attached": archive_attached,
        "archive_override_sha256": archive_digest,
        "runtime_override_sha256": None,
        "shared_root_contract": "stable_app_dir_v1",
        "services": services,
    }
    evidence_root = app_dir / "data/update-runtime/staging"
    with tempfile.TemporaryDirectory(
        prefix=".target-evidence-",
        dir=evidence_root,
    ) as temporary:
        temporary_root = Path(temporary)
        compose_path = temporary_root / "compose.json"
        image_path = temporary_root / "images.json"
        atomic_write_json(compose_path, compose_evidence)
        atomic_write_json(image_path, image_evidence)
        finalized = _parse_command_json(
            run_command(
                [
                    "python3",
                    str(slot_tool),
                    "finalize",
                    "--app-dir",
                    str(app_dir),
                    "--request-id",
                    request_id,
                    "--compose-evidence-file",
                    str(compose_path),
                    "--image-evidence-file",
                    str(image_path),
                ],
                timeout=300,
                error_code="slot_target_finalize_failed",
                error_message="Trusted target slot could not be finalized.",
            ),
            error_code="slot_target_finalize_failed",
            error_message="Trusted target slot returned invalid final evidence.",
        )
    if (
        finalized.get("slot_id") != slot_id
        or finalized.get("status") not in {"published", "reused"}
    ):
        raise BridgeError(
            "slot_target_finalize_failed",
            "Trusted target final evidence is contradictory.",
        )
    print("target_slot_prepare=PASS")
    print(f"target_slot={slot_id}")
    print("activation_enabled=true")
    return 0


def prepare_initial_install_slot(args: argparse.Namespace) -> int:
    """Build/finalize an inventory-bound fresh-install slot without activation."""

    app_dir = require_app_dir(args.app_dir)
    source_input = Path(args.source_dir)
    try:
        source_input.lstat()
        source_dir = source_input.resolve(strict=True)
    except OSError as exc:
        raise BridgeError(
            "initial_source_invalid",
            "Initial source is unavailable.",
        ) from exc
    if source_input.is_symlink() or not source_dir.is_dir():
        raise BridgeError("initial_source_invalid", "Initial source is unsafe.")
    request_id = require_request_id(args.request_id)
    declared_version = str(args.declared_version or "")
    project_name = require_project_name(args.project_name)
    slot_tool = source_dir / "scripts/km-vms-release-slots.py"
    if slot_tool.is_symlink() or not slot_tool.is_file():
        raise BridgeError("slot_engine_missing", "Initial source has no slot engine.")
    stage_payload = _parse_command_json(
        run_command(
            [
                "python3",
                str(slot_tool),
                "stage-initial",
                "--app-dir",
                str(app_dir),
                "--source-dir",
                str(source_dir),
                "--request-id",
                request_id,
                "--declared-version",
                declared_version,
            ],
            timeout=300,
            error_code="slot_initial_stage_failed",
            error_message="Initial source could not be materialized.",
        ),
        error_code="slot_initial_stage_failed",
        error_message="Initial source returned invalid staging evidence.",
    )
    slot_id = str(stage_payload.get("slot_id") or "")
    if not re.fullmatch(r"initial-[0-9a-f]{64}", slot_id):
        raise BridgeError("slot_initial_stage_failed", "Initial slot identity is invalid.")
    if stage_payload.get("status") == "reused":
        manifest = stage_payload.get("manifest")
        if type(manifest) is not dict:
            raise BridgeError("slot_initial_stage_failed", "Reused initial slot has no manifest.")
        verify_immutable_images(manifest.get("image_evidence", {}))
        print("initial_slot_prepare=REUSED")
        print(f"initial_slot={slot_id}")
        return 0
    if stage_payload.get("status") != "staged":
        raise BridgeError("slot_initial_stage_failed", "Initial slot did not reach staged state.")
    staged_source = Path(str(stage_payload.get("source_path") or ""))
    if not staged_source.is_absolute() or not staged_source.is_dir():
        raise BridgeError("slot_initial_stage_failed", "Initial staged source path is invalid.")

    target_env = os.environ.copy()
    target_env["COMPOSE_PROJECT_NAME"] = project_name
    target_env["KM_VMS_RELEASE_IMAGE_TAG"] = slot_id
    target_env["KM_VMS_ALLOW_PREBOOTSTRAP_COMPOSE"] = "1"
    previous_prebootstrap = os.environ.get("KM_VMS_ALLOW_PREBOOTSTRAP_COMPOSE")
    os.environ["KM_VMS_ALLOW_PREBOOTSTRAP_COMPOSE"] = "1"
    try:
        compose = compose_base(
            app_dir,
            project_name,
            source_dir=staged_source,
            include_archive_override=True,
        )
    finally:
        if previous_prebootstrap is None:
            os.environ.pop("KM_VMS_ALLOW_PREBOOTSTRAP_COMPOSE", None)
        else:
            os.environ["KM_VMS_ALLOW_PREBOOTSTRAP_COMPOSE"] = previous_prebootstrap
    config = run_command(
            [*compose, "config", "--format", "json"],
        timeout=60,
        error_code="slot_compose_evidence_failed",
        error_message="Initial Compose plan could not be validated.",
        env=target_env,
    )
    services = _compose_services(compose, env=target_env)
    if not set(TARGET_EVIDENCE_SERVICES).issubset(services):
        raise BridgeError("slot_compose_evidence_failed", "Initial Compose plan lacks a required service.")
    image_refs = _compose_image_refs(compose, env=target_env)
    run_command(
        [*compose, "build", *TARGET_BUILD_SERVICES],
        timeout=3600,
        error_code="slot_initial_build_failed",
        error_message="Initial images could not be built.",
        env=target_env,
    )
    nginx_ref = image_refs.get("nginx")
    if not nginx_ref:
        raise BridgeError("slot_image_evidence_missing", "Initial Nginx image plan is incomplete.")
    if run_command(
        ["docker", "image", "inspect", "--format", "{{.Id}}", nginx_ref],
        timeout=30,
        error_code="slot_initial_pull_failed",
        error_message="Initial Nginx image could not be inspected.",
        check=False,
    ).returncode != 0:
        run_command(
            [*compose, "pull", "nginx"],
            timeout=600,
            error_code="slot_initial_pull_failed",
            error_message="Initial Nginx image could not be prepared.",
            env=target_env,
        )
    raw_images: dict[str, Any] = {"schema_version": 1, "services": {}}
    for service in TARGET_EVIDENCE_SERVICES:
        image_ref = image_refs.get(service)
        if not image_ref:
            raise BridgeError("slot_image_evidence_missing", "Initial image plan is incomplete.")
        if service != "nginx" and not image_ref.endswith(f":{slot_id}"):
            raise BridgeError("slot_image_evidence_failed", "Initial built image used a mutable tag.")
        raw_images["services"][service] = {
            "image_id": _image_id_for_ref(image_ref),
            "source_image_ref": image_ref,
        }
    image_evidence = preserve_slot_images(
        raw_images,
        project_name=project_name,
        slot_id=slot_id,
    )
    archive_attached, archive_digest = _archive_override_evidence(app_dir, project_name)
    plan_digest = _normalized_compose_digest(
        config.stdout,
        app_dir=app_dir,
        source_dir=staged_source,
    )
    compose_evidence = {
        "schema_version": 1,
        "project_name": project_name,
        "project_directory": "source",
        "captured_plan_sha256": plan_digest,
        "slot_plan_sha256": plan_digest,
        "archive_override_attached": archive_attached,
        "archive_override_sha256": archive_digest,
        "runtime_override_sha256": None,
        "shared_root_contract": "stable_app_dir_v1",
        "services": services,
    }
    evidence_root = app_dir / "data/update-runtime/staging"
    with tempfile.TemporaryDirectory(prefix=".initial-evidence-", dir=evidence_root) as temporary:
        temporary_root = Path(temporary)
        compose_path = temporary_root / "compose.json"
        image_path = temporary_root / "images.json"
        atomic_write_json(compose_path, compose_evidence)
        atomic_write_json(image_path, image_evidence)
        finalized = _parse_command_json(
            run_command(
                [
                    "python3",
                    str(slot_tool),
                    "finalize",
                    "--app-dir",
                    str(app_dir),
                    "--request-id",
                    request_id,
                    "--compose-evidence-file",
                    str(compose_path),
                    "--image-evidence-file",
                    str(image_path),
                ],
                timeout=300,
                error_code="slot_initial_finalize_failed",
                error_message="Initial slot could not be finalized.",
            ),
            error_code="slot_initial_finalize_failed",
            error_message="Initial slot returned invalid final evidence.",
        )
    if finalized.get("slot_id") != slot_id or finalized.get("status") not in {"published", "reused"}:
        raise BridgeError("slot_initial_finalize_failed", "Initial final evidence is contradictory.")
    print("initial_slot_prepare=PASS")
    print(f"initial_slot={slot_id}")
    return 0


def publish_current_installed_projection(args: argparse.Namespace) -> int:
    """Publish active-slot evidence using the final canonical Compose plan."""

    app_dir = require_app_dir(args.app_dir)
    project_name = resolve_stable_project_name(
        app_dir,
        str(args.project_name or "").strip() or None,
    )
    bootstrap = load_stable_bootstrap(app_dir)
    try:
        slot_id, source_dir, _manifest = bootstrap.resolve_authority(
            app_dir,
            project_name=project_name,
            repair=False,
        )
    except Exception as exc:
        raise BridgeError(
            getattr(exc, "code", "installed_projection_authority_invalid"),
            "Installed-slot projection authority is unavailable.",
        ) from exc
    engine = load_slot_engine(source_dir)
    try:
        binding = capture_slot_deployment_binding(
            app_dir,
            project_name,
            slot_id,
            engine=engine,
        )
        projection = engine.publish_installed_slot_projection(
            app_dir,
            binding=binding,
        )
    except Exception as exc:
        raise BridgeError(
            getattr(exc, "code", "installed_projection_publish_failed"),
            "Installed-slot projection could not be published.",
        ) from exc
    print("installed_projection=PASS")
    print(f"installed_projection_slot={projection['slot_id']}")
    print(
        "installed_projection_compose_sha256="
        f"{binding['compose_plan_sha256']}"
    )
    return 0


def _run_permission_contract(
    gate: Path,
    root: Path,
    *,
    contract: str,
    action: str,
    compatibility: bool = False,
) -> None:
    if gate.is_symlink() or not gate.is_file():
        raise BridgeError(
            "permission_gate_missing",
            "Required permission authority is unavailable.",
        )
    try:
        gate_text = gate.read_text(encoding="utf-8", errors="strict")
    except (OSError, UnicodeError) as exc:
        raise BridgeError(
            "permission_gate_invalid",
            "Required permission authority cannot be inspected.",
        ) from exc
    command = ["sh", str(gate)]
    if "--contract" in gate_text:
        command.extend(["--contract", contract])
    elif not compatibility:
        raise BridgeError(
            "permission_contract_unsupported",
            "Required permission contract is unavailable.",
        )
    elif contract == "legacy":
        command.append("--preflight-existing")
    command.extend([f"--{action}", "--app-dir", str(root)])
    result = run_command(
        command,
        timeout=PERMISSION_GATE_TIMEOUT_SECONDS,
        error_code="permission_contract_failed",
        error_message="Permission contract verification failed.",
        check=False,
    )
    if result.returncode != 0 or "permission_gate=PASS" not in result.stdout:
        raise BridgeError(
            "permission_contract_failed",
            "Permission contract verification failed.",
        )


def _bridge_handoff_executor() -> BridgeHandoffExecutor:
    return BridgeHandoffExecutor(
        _run_permission_contract, bind_legacy_adopted_slot_as_active, capture_installed_source_identity, capture_slot_runtime_binding, load_slot_engine, load_source_bootstrap, normalize_archive_roots_override, prepare_legacy_adopted_slot, run_command, inspected_container_image,
    )


def _permission_gate_supports_contract(gate: Path) -> bool:
    return _bridge_handoff_executor()._permission_gate_supports_contract(gate)


def _installed_entry_supports_project_handoff(
    app_dir: Path,
) -> bool:
    return _bridge_handoff_executor()._installed_entry_supports_project_handoff(app_dir)


def classify_installed_update_contract(
    app_dir: Path,
    active: tuple[str, Path] | None,
    *,
    engine: Any,
) -> str:
    return _bridge_handoff_executor().classify_installed_update_contract(app_dir, active, engine=engine)


def install_stable_bootstrap_for_handoff(
    app_dir: Path,
    target_source_dir: Path,
    *,
    engine: Any,
    active_source: Path | None,
    contract_family: str,
) -> Any:
    return _bridge_handoff_executor().install_stable_bootstrap_for_handoff(app_dir, target_source_dir, engine=engine, active_source=active_source, contract_family=contract_family)


def handoff(args: argparse.Namespace) -> int:
    return _bridge_handoff_executor().handoff(args)


















def run_command(
    args: Sequence[str],
    *,
    timeout: int,
    error_code: str,
    error_message: str,
    check: bool = True,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            list(args),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BridgeError(error_code, error_message) from exc
    if check and result.returncode != 0:
        raise BridgeError(error_code, error_message)
    return result


def docker_compose_command() -> list[str]:
    configured = str(os.getenv("KM_VMS_DOCKER_COMPOSE") or "").strip()
    kind = str(
        os.getenv("KM_VMS_DOCKER_COMPOSE_KIND") or ""
    ).strip()
    if not configured:
        return ["docker", "compose"]
    if (
        any(char.isspace() or char in "\r\n\x00" for char in configured)
        or kind not in {"plugin", "standalone"}
    ):
        raise BridgeError(
            "compose_unavailable",
            "Docker Compose command binding is invalid.",
        )
    return (
        [configured, "compose"]
        if kind == "plugin"
        else [configured]
    )


def ensure_docker_runtime() -> None:
    run_command(
        ["docker", "version"],
        timeout=20,
        error_code="docker_unavailable",
        error_message="Docker daemon is unavailable to the update-helper bridge.",
    )
    run_command(
        [*docker_compose_command(), "version"],
        timeout=20,
        error_code="compose_unavailable",
        error_message="Docker Compose is unavailable to the update-helper bridge.",
    )


def docker_image_id(image: str) -> str:
    result = run_command(
        ["docker", "image", "inspect", "--format", "{{.Id}}", image],
        timeout=30,
        error_code="helper_image_missing",
        error_message="The target update-helper image was not prepared.",
    )
    return require_image_id(result.stdout.strip())


def inspected_container_image(name_or_id: str) -> str | None:
    result = run_command(
        ["docker", "inspect", "--format", "{{.Image}}", name_or_id],
        timeout=20,
        error_code="container_inspect_failed",
        error_message="Cannot inspect the update-helper bridge container.",
        check=False,
    )
    if result.returncode != 0:
        return None
    return require_image_id(result.stdout.strip())






def run_target_permission_gate(app_dir: Path) -> None:
    bootstrap = load_stable_bootstrap(app_dir)
    try:
        _slot_id, source_dir, _manifest = bootstrap.resolve_authority(
            app_dir,
            repair=False,
        )
    except Exception as exc:
        raise BridgeError(
            getattr(exc, "code", "target_authority_invalid"),
            "Canonical target authority is unavailable.",
        ) from exc
    gate = source_dir / "scripts/km-vms-permission-gate.sh"
    if gate.is_symlink() or not gate.is_file():
        raise BridgeError(
            "target_permission_gate_missing",
            "Canonical target permission gate is unavailable.",
        )
    for contract, inspected_root, error_code, error_message in (
        (
            "source",
            source_dir,
            "target_permission_check_failed",
            "Immutable target source permissions failed verification.",
        ),
        (
            "stable-runtime",
            app_dir,
            "stable_permission_check_failed",
            "Stable runtime permissions failed verification.",
        ),
    ):
        result = run_command(
            [
                "sh",
                str(gate),
                "--contract",
                contract,
                "--check",
                "--app-dir",
                str(inspected_root),
            ],
            timeout=PERMISSION_GATE_TIMEOUT_SECONDS,
            error_code=error_code,
            error_message=error_message,
            check=False,
        )
        if result.returncode != 0:
            raise BridgeError(error_code, error_message)
        output_lines = set(result.stdout.splitlines())
        required_lines = {
            "permission_gate=PASS",
            "permission_action=check",
            f"permission_app_dir={inspected_root}",
            f"permission_contract={contract}",
        }
        if not required_lines.issubset(output_lines):
            raise BridgeError(
                "target_permission_result_invalid",
                "Target product permission gate returned incomplete success evidence.",
            )


def schedule_refresh(
    *,
    app_dir: Path,
    project_name: str,
    helper_image: str,
    request_id: str,
    expected_image_id: str,
    timeout_seconds: int,
    bridge_script: Path | None = None,
    target_slot: str | None = None,
) -> str:
    return _bridge_handoff_executor().schedule_refresh(app_dir=app_dir, project_name=project_name, helper_image=helper_image, request_id=request_id, expected_image_id=expected_image_id, timeout_seconds=timeout_seconds, bridge_script=bridge_script, target_slot=target_slot)


def bootstrap(args: argparse.Namespace) -> int:
    app_dir = require_app_dir(args.app_dir or os.getenv("KM_VMS_BOOTSTRAP_APP_DIR", ""))
    project_name = resolve_stable_project_name(
        app_dir,
        args.project_name
        or os.getenv("KM_VMS_BOOTSTRAP_PROJECT_NAME", "")
        or None,
    )
    helper_image = require_helper_image(
        args.helper_image or os.getenv("KM_VMS_BOOTSTRAP_HELPER_IMAGE", "")
    )
    explicit_request_binding = bool(args.require_request_id)
    env_request_id = os.getenv("KM_VMS_UPDATE_CONTROL_REQUEST_ID", "").strip()
    required_request_id = (
        require_request_id(args.require_request_id)
        if args.require_request_id
        else require_request_id(env_request_id)
        if env_request_id
        else None
    )
    if (
        args.require_request_id
        and env_request_id
        and require_request_id(env_request_id) != required_request_id
    ):
        raise BridgeError(
            "active_request_mismatch",
            "Explicit and helper-owned update request identities differ.",
        )
    raw_timeout = args.timeout_seconds
    if raw_timeout is None:
        try:
            raw_timeout = int(
                os.getenv("KM_VMS_BOOTSTRAP_TIMEOUT_SECONDS", str(DEFAULT_TIMEOUT_SECONDS))
            )
        except ValueError as exc:
            raise BridgeError("timeout_invalid", "Refresh timeout must be an integer.") from exc
    timeout_seconds = require_timeout(raw_timeout)
    ensure_docker_runtime()

    control_dir = app_dir / "data/update-control"
    status_record = read_status(control_dir / "update-status.json")
    if status_record is None:
        if required_request_id:
            raise BridgeError("active_status_missing", "The expected active update status is missing.")
        print("update_helper_bootstrap=NO_ACTIVE_UPDATE")
        return 0

    request_id, status, _payload = status_record
    if status not in ACTIVE_STATUSES:
        if required_request_id:
            raise BridgeError("active_status_missing", "The expected update is not active.")
        print("update_helper_bootstrap=NO_ACTIVE_UPDATE")
        return 0
    if required_request_id and request_id != required_request_id:
        raise BridgeError("active_request_mismatch", "The active update does not match the required request.")
    if request_id is None:
        raise BridgeError("status_request_invalid", "Active update status has no canonical request identity.")

    run_target_permission_gate(app_dir)
    capture_installed_source_identity(
        app_dir,
        request_id=request_id,
    )
    archive_override_changed = normalize_archive_roots_override(app_dir)
    if archive_override_changed and not explicit_request_binding:
        raise BridgeError(
            "compose_reparse_required",
            "Generated archive-root mounts were normalized; Compose must reparse them before schema recovery.",
        )
    expected_image_id = docker_image_id(helper_image)
    receipt_file = control_dir / "update-helper-refresh.json"
    validate_receipt_binding(receipt_file, request_id, expected_image_id)

    result = schedule_refresh(
        app_dir=app_dir,
        project_name=project_name,
        helper_image=helper_image,
        request_id=request_id,
        expected_image_id=expected_image_id,
        timeout_seconds=timeout_seconds,
    )
    print("permission_gate=PASS")
    print("permission_contract=source+stable-runtime")
    print("update_helper_bootstrap=PASS" if result == "scheduled" else "update_helper_bootstrap=ALREADY_SCHEDULED")
    print(f"update_helper_request_id={request_id}")
    print(f"update_helper_expected_image_id={expected_image_id}")
    return 0


def wait_for_terminal_status(
    status_file: Path,
    *,
    request_id: str,
    timeout_seconds: int,
    poll_seconds: int = DEFAULT_POLL_SECONDS,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        record = read_status(status_file)
        if record is None:
            time.sleep(poll_seconds)
            continue
        observed_request_id, status, payload = record
        if observed_request_id != request_id:
            raise BridgeError("status_request_mismatch", "Update status changed to another request during helper handoff.")
        if status == "completed":
            validate_completed_status(payload, request_id)
            return payload
        if status in TERMINAL_STATUSES:
            raise BridgeError("update_not_completed", "The current update reached a non-success terminal state.")
        if status in INACTIVE_STATUSES:
            raise BridgeError("update_status_inactive", "The current update became inactive before terminal completion.")
        time.sleep(poll_seconds)
    raise BridgeError("terminal_wait_timeout", "Timed out waiting for terminal update completion.")


def acquire_helper_transition_lease(control_dir: Path):
    lease_file = control_dir / "update-helper-claim.lock"
    try:
        stream = lease_file.open("a+", encoding="utf-8")
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        return stream
    except OSError as exc:
        try:
            stream.close()
        except (NameError, OSError):
            pass
        raise BridgeError("helper_lease_unavailable", "Cannot inspect the active update-helper lease.") from exc


def release_helper_transition_lease(stream: Any) -> None:
    try:
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    finally:
        stream.close()


def compose_base(
    app_dir: Path,
    project_name: str,
    *,
    source_dir: Path | None = None,
    project_directory: Path | None = None,
    runtime_override: Path | None = None,
    image_override: Path | None = None,
    include_archive_override: bool = True,
) -> list[str]:
    source = source_dir or app_dir
    if source.is_symlink() or not (source / "docker-compose.yml").is_file():
        raise BridgeError(
            "slot_compose_evidence_failed",
            "Compose product source is unavailable or unsafe.",
        )
    compose_project_directory = project_directory or source
    if not compose_project_directory.is_absolute():
        raise BridgeError(
            "slot_compose_evidence_failed",
            "Compose project directory must be absolute.",
        )
    command = [
        *docker_compose_command(),
        "--env-file",
        str(app_dir / ".env"),
        "--project-directory",
        str(compose_project_directory),
        "-f",
        str(source / "docker-compose.yml"),
        "-p",
        project_name,
    ]
    gpu_override = source / "deploy/compose/optional-gpu.yml"
    if gpu_override.exists() or gpu_override.is_symlink():
        gpu_selector = source / "scripts/km-vms-optional-gpu.py"
        if gpu_selector.is_symlink() or not gpu_selector.is_file():
            raise BridgeError("optional_gpu_invalid", "Optional GPU selector is unavailable or unsafe.")
        selected_gpu = run_command(
            [sys.executable, "-B", str(gpu_selector), "--app-dir", str(app_dir),
             "--source-dir", str(source)],
            timeout=35,
            error_code="optional_gpu_invalid",
            error_message="Optional GPU configuration could not be selected.",
        ).stdout.strip()
        if selected_gpu:
            if selected_gpu != str(gpu_override):
                raise BridgeError("optional_gpu_invalid", "Optional GPU selection escaped the product source.")
            command.extend(["-f", selected_gpu])
    if runtime_override is None:
        possible = source.parent / "docker-compose.runtime-override.yml"
        if (
            source.name == "source"
            and possible.is_file()
            and not possible.is_symlink()
        ):
            runtime_override = possible
    if runtime_override is not None:
        if (
            not runtime_override.is_absolute()
            or runtime_override.is_symlink()
            or not runtime_override.is_file()
        ):
            raise BridgeError(
                "slot_runtime_override_failed",
                "Release-slot runtime Compose override is unavailable or unsafe.",
            )
        command.extend(["-f", str(runtime_override)])
    if image_override is not None:
        if (
            not image_override.is_absolute()
            or image_override.is_symlink()
            or not image_override.is_file()
        ):
            raise BridgeError(
                "slot_image_override_failed",
                "Release-slot image override is unavailable or unsafe.",
            )
        command.extend(["-f", str(image_override)])
    archive_override = protected_archive_override(app_dir, project_name) if include_archive_override else None
    if archive_override is not None:
        command.extend(["-f", str(archive_override)])
    bootstrap_script = (
        app_dir
        / "data/update-runtime/bootstrap/current/km-vms-bootstrap.py"
    )
    if (
        os.getenv("KM_VMS_ALLOW_PREBOOTSTRAP_COMPOSE") == "1"
        and not bootstrap_script.exists()
    ):
        return command
    if bootstrap_script.is_symlink() or not bootstrap_script.is_file():
        raise BridgeError(
            "stable_bootstrap_missing",
            "Stable bootstrap authority is unavailable.",
        )
    spec = importlib.util.spec_from_file_location(
        "km_vms_bridge_bootstrap",
        bootstrap_script,
    )
    if spec is None or spec.loader is None:
        raise BridgeError(
            "stable_bootstrap_invalid",
            "Stable bootstrap authority cannot be loaded.",
        )
    bootstrap = importlib.util.module_from_spec(spec)
    try:
        _exec_module_without_bytecode(spec, bootstrap)
        lifecycle = bootstrap.lifecycle_override_path(app_dir)
    except Exception as exc:
        raise BridgeError(
            getattr(exc, "code", "stable_bootstrap_invalid"),
            "Stable lifecycle override is invalid.",
        ) from exc
    command.extend(["-f", str(lifecycle)])
    return command


def recreate_and_verify_helper(
    *,
    app_dir: Path,
    project_name: str,
    helper_image: str,
    expected_image_id: str,
    target_slot: str | None = None,
    engine: Any | None = None,
) -> str:
    environment: dict[str, str] | None = None
    temporary: tempfile.TemporaryDirectory[str] | None = None
    try:
        if target_slot is None:
            if docker_image_id(helper_image) != expected_image_id:
                raise BridgeError(
                    "prepared_image_changed",
                    "The prepared update-helper image changed before activation.",
                )
            compose = compose_base(app_dir, project_name)
        else:
            if engine is None:
                raise BridgeError(
                    "slot_engine_missing",
                    "Release-slot engine is unavailable.",
                )
            temporary = tempfile.TemporaryDirectory(
                prefix="km-vms-helper-refresh-"
            )
            compose, environment, _source, manifest = slot_compose(
                app_dir,
                project_name,
                target_slot,
                engine=engine,
                override_root=Path(temporary.name),
                with_image_override=True,
            )
            helper = manifest["image_evidence"]["services"].get(
                "update-helper"
            )
            if (
                type(helper) is not dict
                or helper.get("image_id") != expected_image_id
                or helper.get("immutable_image_ref") != helper_image
            ):
                raise BridgeError(
                    "prepared_image_changed",
                    "Prepared target helper evidence changed before handoff.",
                )
        run_command(
            [
                *compose,
                "up",
                "-d",
                "--no-build",
                "--no-deps",
                "--force-recreate",
                "update-helper",
            ],
            timeout=300,
            error_code="helper_recreate_failed",
            error_message="Docker Compose could not recreate update-helper.",
            env=environment,
        )
        result = run_command(
            [*compose, "ps", "-q", "update-helper"],
            timeout=30,
            error_code="helper_identity_missing",
            error_message="Recreated update-helper container identity is unavailable.",
            env=environment,
        )
    finally:
        if temporary is not None:
            temporary.cleanup()
    container_id = result.stdout.strip().lower()
    if not CONTAINER_ID_RE.fullmatch(container_id):
        raise BridgeError("helper_identity_missing", "Recreated update-helper container identity is unavailable.")

    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        running = run_command(
            ["docker", "inspect", "--format", "{{.State.Running}}", container_id],
            timeout=20,
            error_code="helper_inspect_failed",
            error_message="Cannot inspect recreated update-helper.",
            check=False,
        )
        if running.returncode == 0 and running.stdout.strip() == "true":
            break
        time.sleep(1)
    else:
        raise BridgeError("helper_not_running", "Recreated update-helper did not reach running state.")

    if inspected_container_image(container_id) != expected_image_id:
        raise BridgeError("helper_image_mismatch", "Recreated update-helper is not using the prepared target image.")
    running = run_command(
        ["docker", "inspect", "--format", "{{.State.Running}}", container_id],
        timeout=20,
        error_code="helper_inspect_failed",
        error_message="Cannot inspect recreated update-helper.",
    )
    if running.stdout.strip() != "true":
        raise BridgeError("helper_not_running", "Recreated update-helper is not running after runtime verification.")
    return container_id


def refresh(args: argparse.Namespace) -> int:
    app_dir = require_app_dir(args.app_dir)
    project_name = resolve_stable_project_name(
        app_dir,
        str(args.project_name or "").strip() or None,
    )
    helper_image = require_helper_image(args.helper_image)
    request_id = require_request_id(args.request_id)
    expected_image_id = require_image_id(args.expected_image_id)
    timeout_seconds = require_timeout(args.timeout_seconds)
    target_slot = str(getattr(args, "target_slot", None) or "") or None
    control_dir = app_dir / "data/update-control"
    receipt_file = control_dir / "update-helper-refresh.json"
    write_receipt(
        receipt_file,
        request_id=request_id,
        status="waiting_for_terminal",
        expected_image_id=expected_image_id,
        message="Waiting for exact terminal update completion.",
    )
    engine = None
    try:
        if target_slot is not None:
            try:
                engine = load_slot_engine(bridge_source_root())
                target_slot = engine.require_slot_id(target_slot, target=True)
                journal = engine.read_activation_journal(app_dir)
                active = engine.read_active_slot(app_dir)
            except Exception as exc:
                raise BridgeError(
                    getattr(exc, "code", "activation_journal_invalid"),
                    "Target helper handoff evidence is invalid.",
                ) from exc
            if (
                journal["request_id"] != request_id
                or journal["phase"] != "completed"
                or journal["target"]["slot_id"] != target_slot
                or active is None
                or active[0] != target_slot
            ):
                raise BridgeError(
                    "helper_handoff_conflict",
                    "Target helper handoff does not match completed activation.",
                )
        ensure_docker_runtime()
        helper_lease = acquire_helper_transition_lease(control_dir)
        try:
            wait_for_terminal_status(
                control_dir / "update-status.json",
                request_id=request_id,
                timeout_seconds=timeout_seconds,
            )
        finally:
            release_helper_transition_lease(helper_lease)
        write_receipt(
            receipt_file,
            request_id=request_id,
            status="recreating",
            expected_image_id=expected_image_id,
            message="Activating the prepared target update-helper image.",
        )
        container_id = recreate_and_verify_helper(
            app_dir=app_dir,
            project_name=project_name,
            helper_image=helper_image,
            expected_image_id=expected_image_id,
            target_slot=target_slot,
            engine=engine,
        )
        write_receipt(
            receipt_file,
            request_id=request_id,
            status="completed",
            expected_image_id=expected_image_id,
            helper_container_id=container_id,
            message="update-helper was recreated and its ACL runtime was verified.",
        )
    except BridgeError as exc:
        try:
            write_receipt(
                receipt_file,
                request_id=request_id,
                status="failed",
                expected_image_id=expected_image_id,
                message=exc.code,
            )
        except BridgeError:
            pass
        raise

    print("update_helper_refresh=PASS")
    print(f"update_helper_request_id={request_id}")
    print(f"update_helper_container_id={container_id}")
    print(f"update_helper_image_id={expected_image_id}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="KM VMS update-helper legacy transition bridge")
    subparsers = parser.add_subparsers(dest="command", required=True)

    bootstrap_parser = subparsers.add_parser("bootstrap", help="schedule a refresh for an active update")
    bootstrap_parser.add_argument("--app-dir")
    bootstrap_parser.add_argument("--project-name")
    bootstrap_parser.add_argument("--helper-image")
    bootstrap_parser.add_argument("--require-request-id")
    bootstrap_parser.add_argument(
        "--timeout-seconds",
        type=int,
        default=None,
    )
    bootstrap_parser.set_defaults(handler=bootstrap)

    handoff_parser = subparsers.add_parser(
        "handoff",
        help="normalize source identity and schema request before overlay",
    )
    handoff_parser.add_argument("--app-dir", required=True)
    handoff_parser.add_argument("--target-source-dir", required=True)
    handoff_parser.add_argument("--request-id", required=True)
    handoff_parser.add_argument("--project-name")
    handoff_parser.add_argument("--terminal", action="store_true")
    handoff_parser.add_argument("--trusted-commit")
    handoff_parser.add_argument("--declared-version")
    handoff_parser.set_defaults(handler=handoff)

    target_parser = subparsers.add_parser(
        "prepare-target",
        help="prepare immutable target slot without activation",
    )
    target_parser.add_argument("--app-dir", required=True)
    target_parser.add_argument("--target-source-dir", required=True)
    target_parser.add_argument("--request-id", required=True)
    target_parser.add_argument("--trusted-commit", required=True)
    target_parser.add_argument("--declared-version", required=True)
    target_parser.add_argument("--project-name", required=True)
    target_parser.set_defaults(handler=prepare_trusted_target_slot)

    initial_parser = subparsers.add_parser(
        "prepare-initial",
        help="prepare one inventory-bound fresh-install slot",
    )
    initial_parser.add_argument("--app-dir", required=True)
    initial_parser.add_argument("--source-dir", required=True)
    initial_parser.add_argument("--request-id", required=True)
    initial_parser.add_argument("--declared-version", required=True)
    initial_parser.add_argument("--project-name", required=True)
    initial_parser.set_defaults(handler=prepare_initial_install_slot)

    projection_parser = subparsers.add_parser(
        "publish-installed-projection",
        help="publish active-slot evidence using the final Compose plan",
    )
    projection_parser.add_argument("--app-dir", required=True)
    projection_parser.add_argument("--project-name", required=True)
    projection_parser.set_defaults(
        handler=publish_current_installed_projection
    )

    activate_parser = subparsers.add_parser(
        "activate-target",
        help="activate one prepared trusted target with automatic rollback",
    )
    activate_parser.add_argument("--app-dir", required=True)
    activate_parser.add_argument("--project-name", required=True)
    activate_parser.add_argument("--request-id", required=True)
    activate_parser.add_argument("--previous-slot", required=True)
    activate_parser.add_argument("--target-slot", required=True)
    activate_parser.add_argument("--target-commit", required=True)
    activate_parser.add_argument("--target-version", required=True)
    activate_parser.add_argument("--terminal", action="store_true")
    activate_parser.set_defaults(handler=activate_or_resume)

    resume_parser = subparsers.add_parser(
        "resume-activation",
        help="resume one unfinished journaled activation",
    )
    resume_parser.add_argument("--app-dir", required=True)
    resume_parser.add_argument("--project-name", required=True)
    resume_parser.add_argument("--request-id", required=True)
    resume_parser.add_argument("--terminal", action="store_true")
    resume_parser.set_defaults(
        handler=activate_or_resume,
        previous_slot=None,
        target_slot=None,
        target_commit=None,
        target_version=None,
    )

    refresh_parser = subparsers.add_parser("refresh", help="wait for completion and recreate update-helper")
    refresh_parser.add_argument("--app-dir", required=True)
    refresh_parser.add_argument("--project-name", required=True)
    refresh_parser.add_argument("--helper-image", required=True)
    refresh_parser.add_argument("--request-id", required=True)
    refresh_parser.add_argument("--expected-image-id", required=True)
    refresh_parser.add_argument("--target-slot")
    refresh_parser.add_argument("--timeout-seconds", type=int, default=DEFAULT_TIMEOUT_SECONDS)
    refresh_parser.set_defaults(handler=refresh)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        return int(args.handler(args))
    except BridgeError as exc:
        print(f"ERROR [{exc.code}]: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
