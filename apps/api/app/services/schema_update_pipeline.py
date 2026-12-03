from __future__ import annotations

import argparse
import json
import sys
from contextlib import contextmanager
from typing import Any, Callable

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db.session import engine
from app.services import (
    operation_recovery,
    schema_migration_gate,
    schema_preparation,
)
from app.services.backup_before_upgrade import (
    BackupExecutionConfig,
    build_backup_plan,
    create_backup_before_upgrade,
)
from app.services.schema_migrations import PRODUCTION_MIGRATIONS
from app.services.schema_update_control import (
    CONTROL_ROOT,
    SAFE_SUBJECT_RE,
    SchemaControlError,
    TARGET_SCHEMA_VERSION,
    acquire_schema_lock,
    atomic_write,
    load_initial_update_context,
    release_schema_lock,
    stable_failure_reason,
    utc_now,
    validate_released_source_history,
)


MUTATION_STATE_PATH = CONTROL_ROOT / "schema-mutation-state.json"

PREVIOUS_RUNTIME_COMPATIBLE_MIGRATION_IDS = frozenset(
    {
        "stage13_5_4_10_1_storage_operations_foundation_v2",
        "stage13_5_4_10_1_1_operation_lineage_v3",
        "stage13_5_4_10_2_retention_disk_protection_v4",
        "stage13_5_4_10_3_archive_integrity_v5",
        "stage13_5_4_10_4_archive_migration_v6",
        "stage13_5_4_10_5_2_2_integrity_item_state_width_v7",
        "stage660128_remediation_safe_schema_v6_to_v7",
        "stage660128_universal_skipped_release_schema_v8",
        "stage13721_camera_sub_profile_token_schema_v9",
    }
)


def _migration_summary(pending: list[Any]) -> dict[str, Any]:
    from app.services.schema_runtime_compatibility import migration_compatibility_floor
    migration_ids = [migration.migration_id for migration in pending]
    source = pending[0].from_version if pending else TARGET_SCHEMA_VERSION
    declared = [item for item in pending if migration_compatibility_floor(item) is not None]
    incompatible = sorted(item.migration_id for item in pending if
        item.migration_id not in PREVIOUS_RUNTIME_COMPATIBLE_MIGRATION_IDS
        and (migration_compatibility_floor(item) is None or migration_compatibility_floor(item) > source))
    return {
        "source_schema_version": (
            pending[0].from_version
            if pending
            else TARGET_SCHEMA_VERSION
        ),
        "target_schema_version": TARGET_SCHEMA_VERSION,
        "migration_required": bool(pending),
        "migration_count": len(pending),
        "migration_ids": migration_ids,
        "previous_runtime_compatibility": {
            "status": "compatible" if not incompatible else "blocked",
            "evidence_model": "declared_read_write_contract_v1" if declared else "explicit_migration_allowlist_v1",
            "required_previous_runtime_protocol": 1 if declared else 0,
            "compatible_migration_ids": sorted(
                set(migration_ids) - set(incompatible)
            ),
            "unsupported_migration_ids": incompatible,
        },
    }


def read_only_update_preflight(
    db: Session,
) -> tuple[Any, dict[str, Any]]:
    """Resolve the exact target path without writing DB or control state."""

    context = load_initial_update_context(db)
    if context.source_schema_version >= 20:
        from app.services.archive_export_storage import verify_package_store
        verify_package_store(db)
    history = validate_released_source_history(
        db,
        source_schema_version=context.source_schema_version,
        allow_target_rows=False,
    )
    pending = PRODUCTION_MIGRATIONS.path(
        context.source_schema_version,
        TARGET_SCHEMA_VERSION,
    )
    summary = _migration_summary(pending)
    summary["source_schema_version"] = context.source_schema_version
    if pending:
        backup = build_backup_plan(
            db,
            config=BackupExecutionConfig(
                source="in_app_update_schema_preflight"
            ),
            migration_plan_summary=summary,
        )
        if (
            not backup["free_space"]["passed"]
            or not backup["backup_root_persistent"]
        ):
            raise RuntimeError("schema_backup_preflight_failed")
        summary["backup_preflight"] = {
            "required": True,
            "persistent": bool(backup["backup_root_persistent"]),
            "free_space_passed": True,
        }
    else:
        summary["backup_preflight"] = {
            "required": False,
            "persistent": None,
            "free_space_passed": None,
        }
    summary.update(history)
    return context, summary


def _write_mutation_state(
    *,
    context: Any,
    mutation_started: bool,
    state: str,
    backup_id: str | None = None,
) -> None:
    atomic_write(
        MUTATION_STATE_PATH,
        {
            "schema_version": 1,
            "request_id": context.request_id,
            "target_release": context.target_release,
            "target_commit": context.target_commit,
            "mutation_started": mutation_started,
            "state": state,
            "backup_id": backup_id,
            "updated_at": utc_now(),
        },
    )


def _run_phases(
    lock_backend_pid: int,
    *,
    on_mutation_start: Callable[[], None] | None = None,
) -> None:
    schema_preparation.main(
        manage_lock=False,
        pipeline_lock_backend_pid=lock_backend_pid,
        on_mutation_start=on_mutation_start,
    )
    operation_recovery.main(
        manage_lock=False,
        pipeline_lock_backend_pid=lock_backend_pid,
        on_mutation_start=on_mutation_start,
    )
    schema_migration_gate.main(
        manage_lock=False,
        pipeline_lock_backend_pid=lock_backend_pid,
        on_mutation_start=on_mutation_start,
    )


def terminal_schema_owner(db: Session) -> int:
    # A host-initiated update has no web session; bind its ordinary schema
    # request to the uniquely installed active owner, never a guessed user id.
    owners = db.execute(
        text("SELECT id, username FROM users WHERE role='owner' AND is_active ORDER BY id LIMIT 2"),
    ).all()
    if len(owners) != 1:
        raise SchemaControlError("terminal_schema_owner_not_unique")
    owner_id, username = owners[0]
    if type(owner_id) is not int or owner_id <= 0 or not isinstance(username, str) or not SAFE_SUBJECT_RE.fullmatch(username):
        raise SchemaControlError("terminal_schema_owner_invalid")
    return owner_id


def run_update_preflight(*, terminal_owner: bool = False) -> None:
    with Session(engine) as db:
        _context, summary = read_only_update_preflight(db)
        if terminal_owner and summary["migration_required"]:
            summary["terminal_schema_owner_id"] = terminal_schema_owner(db)
    print(
        "schema_migration_required="
        + ("true" if summary["migration_required"] else "false")
    )
    print(
        "schema_source_version="
        + str(summary["source_schema_version"])
    )
    print(
        "schema_target_version="
        + str(summary["target_schema_version"])
    )
    print(
        "schema_previous_runtime_compatible="
        + (
            "true"
            if summary["previous_runtime_compatibility"]["status"]
            == "compatible"
            else "false"
        )
    )
    print(
        "schema_preflight="
        + json.dumps(summary, sort_keys=True, separators=(",", ":"))
    )


@contextmanager
def _pipeline_lock_session():
    # Session.rollback() may return an implicitly acquired connection to the
    # pool. A session-scoped PostgreSQL advisory lock must stay on one checked-
    # out connection until it is explicitly released, not migrate between PIDs.
    with engine.connect() as connection:
        with Session(connection) as db:
            yield db


def run_update_migration() -> None:
    with _pipeline_lock_session() as lock_db:
        lock_backend_pid = acquire_schema_lock(lock_db)
        try:
            context, summary = read_only_update_preflight(lock_db)
            if summary["previous_runtime_compatibility"]["status"] != "compatible":
                raise RuntimeError("schema_previous_runtime_incompatible")
            if not summary["migration_required"]:
                print("schema_migration_required=false")
                return
            _write_mutation_state(
                context=context,
                mutation_started=False,
                state="backup_pending",
            )
            backup = create_backup_before_upgrade(
                lock_db,
                config=BackupExecutionConfig(
                    source="in_app_update_schema"
                ),
                migration_plan_summary=summary,
            )
            # The advisory lock is session-scoped and survives rollback.  Close
            # the read-only preflight/backup transaction before phase workers
            # issue DDL from their own sessions, otherwise our lock session can
            # retain relation locks and block its own migration.
            lock_db.rollback()
            mutation_marked = False

            def mark_mutation_started() -> None:
                nonlocal mutation_marked
                if mutation_marked:
                    return
                _write_mutation_state(
                    context=context,
                    mutation_started=True,
                    state="migrating",
                    backup_id=str(backup["backup_id"]),
                )
                mutation_marked = True

            _run_phases(
                lock_backend_pid,
                on_mutation_start=mark_mutation_started,
            )
            if not mutation_marked:
                raise RuntimeError("schema_mutation_not_started")
            _write_mutation_state(
                context=context,
                mutation_started=True,
                state="completed",
                backup_id=str(backup["backup_id"]),
            )
            print("schema_migration_required=true")
            print("schema_migration=completed")
        finally:
            release_schema_lock(lock_db)


def run_default_pipeline() -> None:
    """Run install/post-overlay phases under one advisory lock."""

    with _pipeline_lock_session() as lock_db:
        lock_backend_pid = acquire_schema_lock(lock_db)
        try:
            _run_phases(lock_backend_pid)
        finally:
            release_schema_lock(lock_db)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="KM VMS schema update pipeline"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--preflight", action="store_true")
    mode.add_argument("--migrate", action="store_true")
    parser.add_argument("--terminal-owner", action="store_true")
    args = parser.parse_args([] if argv is None else argv)
    if args.terminal_owner and not args.preflight:
        parser.error("--terminal-owner requires --preflight")
    if args.preflight:
        if args.terminal_owner:
            run_update_preflight(terminal_owner=True)
        else:
            run_update_preflight()
    elif args.migrate:
        run_update_migration()
    else:
        run_default_pipeline()


def cli(argv: list[str]) -> int:
    try:
        main(argv)
    except Exception as exc:
        # Cross-container diagnostics retain a bounded machine code, never
        # raw SQL, connection strings, or potentially sensitive tracebacks.
        reason = stable_failure_reason(exc, "schema_pipeline_unexpected")
        print(f"schema_failure_reason={reason}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(cli(sys.argv[1:]))
