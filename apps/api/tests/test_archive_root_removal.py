import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import event

from app.models.archive_migration import ArchiveMigrationPlan
from app.models.recording import ArchiveRoot, RecordingSegment
from app.models.storage_operation import StorageOperation
from app.models.user import User
from app.routers import storage
from app.services import archive_migration, archive_root_removal as removal, camera_archive_placement, setup_storage
from app.services.recording_storage import archive_root_public_status, resolve_segment_file_path
from app.services.storage_operations_foundation import database_now
from test_stage13_5_4_10_4_archive_migration import add_camera, add_segment, stage4104, stage4104_postgres


@pytest.fixture
def setup(stage4104, stage4104_postgres, monkeypatch):
    ctx = stage4104
    # The coordinator and its fencing leases deliberately use separate
    # connections. Exercise the product's PostgreSQL locking semantics.
    ctx.owner = User(**{field.name: getattr(ctx.owner, field.name) for field in User.__table__.columns})
    ctx.roots = {key: ArchiveRoot(**{field.name: getattr(root, field.name) for field in ArchiveRoot.__table__.columns})
                 for key, root in ctx.roots.items()}
    ctx.db, ctx.Session, ctx.engine = stage4104_postgres.db, stage4104_postgres.Session, stage4104_postgres.engine
    ctx.db.add_all([ctx.owner, *ctx.roots.values()])
    ctx.db.commit()
    monkeypatch.setattr(archive_migration, "SessionLocal", ctx.Session)
    monkeypatch.setattr(removal, "SessionLocal", ctx.Session)
    monkeypatch.setattr(removal, "RECHECK_AFTER", timedelta(0))
    monkeypatch.setattr(camera_archive_placement, "archive_root_runtime_mount_path", lambda root: Path(root.root_path))
    # Only the privileged NAS helper receipt is mocked. File operations,
    # manifests and operation leases all use separate pytest fixture paths.
    cleanup_calls = []

    def cleanup(root, *, operation_id, **_):
        cleanup_calls.append((root.id, operation_id))
        return {"status": "completed", "cleanup_status": "completed_preserved_nonempty", "operation_id": operation_id,
                "marker_removed": True, "root_directory_removed": False, "root_directory_preserved_reason": "nonempty"}

    monkeypatch.setattr(setup_storage, "request_archive_root_cleanup", cleanup)
    ctx.cleanup_calls = cleanup_calls
    return ctx


def assign(ctx, source="target", name="Dahua 5MP"):
    camera = add_camera(ctx, name=name)
    camera.recording_archive_root_id = ctx.roots[source].id
    ctx.db.commit()
    return camera


def preview(ctx, name="target"):
    return removal.preview_removal(ctx.db, ctx.roots[name].id, ctx.owner)


def choice(model, target_id, *, move=False, confirmed=False):
    return storage.ArchiveRootRemovalRequest(request_id=uuid.uuid4(), target_root_id=target_id,
        mode="move" if move else "delete", confirm_delete=confirmed,
        recording_count=model["recording_count"], scope_hash=model["scope_hash"])


def reopen(ctx):
    ctx.db.rollback()
    ctx.db.expire_all()


def test_preview_is_read_only_and_delete_requires_a_destination_and_confirmed_exact_records(setup):
    ctx = setup
    camera = assign(ctx)
    segment, path = add_segment(ctx, camera, root_name="target")
    model = preview(ctx)
    source = ctx.roots["target"]
    assert model["cameras"] == [{"id": camera.id, "name": camera.name}]
    assert model["recording_count"] == 1 and model["requires_target"]
    assert {item["id"] for item in model["targets"]} == {ctx.roots["source"].id, ctx.roots["third"].id}
    assert source.retirement_status is None and path.exists()
    with pytest.raises(HTTPException) as error:
        removal.start_removal(ctx.db, source.id, choice(model, None, confirmed=True), ctx.owner)
    assert error.value.detail["error"] == "archive_root_removal_target_required"
    reopen(ctx)
    with pytest.raises(HTTPException) as error:
        removal.start_removal(ctx.db, source.id, choice(model, ctx.roots["source"].id), ctx.owner)
    assert error.value.detail["error"] == "archive_root_removal_delete_confirmation_required"
    reopen(ctx)
    assert camera.recording_archive_root_id == source.id and path.exists()
    assert segment.deleted_at is None and not ctx.cleanup_calls


def test_delete_reassigns_camera_and_deletes_only_confirmed_root_even_after_worker_restarts(setup):
    ctx = setup
    camera = assign(ctx)
    source, destination = ctx.roots["target"], ctx.roots["source"]
    segment, path = add_segment(ctx, camera, root_name="target")
    kept, kept_path = add_segment(ctx, camera, root_name="source")
    unrelated = ctx.paths["target"] / "not-owned.txt"
    unrelated.write_text("do not remove")
    payload = choice(preview(ctx), destination.id, confirmed=True)
    job = removal.start_removal(ctx.db, source.id, payload, ctx.owner)
    assert job["status"] == "queued" and removal.start_removal(ctx.db, source.id, payload, ctx.owner) == job
    assert camera.recording_archive_root_id == destination.id and path.exists()
    with pytest.raises(HTTPException) as error:
        storage.delete_archive_root(source.id, storage.ArchiveRootDeleteRequest(confirm=True), ctx.db, ctx.owner)
    assert error.value.detail["error"] == "archive_root_removal_in_progress"
    reopen(ctx)
    assert removal.process_one_removal(lambda: None)
    reopen(ctx)
    assert removal.public_removal(ctx.db, source.id, job["id"])["status"] == "completed"
    assert removal.public_removal(ctx.db, source.id, job["id"])["assignments"]["redirected"] == [camera.id]
    assert not (camera.recording_storage_state or {}).get(camera_archive_placement.REMOVAL_ASSIGNMENT)
    assert ctx.db.get(RecordingSegment, segment.id).deleted_at is not None and not path.exists()
    assert ctx.db.get(RecordingSegment, kept.id).deleted_at is None and kept_path.exists()
    assert source.retired_at is not None and unrelated.read_text() == "do not remove"
    assert ctx.cleanup_calls == [(source.id, job["id"])]


def test_new_recording_after_delete_confirmation_is_never_deleted(setup):
    ctx = setup
    camera = assign(ctx)
    original, original_path = add_segment(ctx, camera, root_name="target")
    source = ctx.roots["target"]
    model = preview(ctx)
    job = removal.start_removal(ctx.db, source.id, choice(model, ctx.roots["source"].id, confirmed=True), ctx.owner)
    later, later_path = add_segment(ctx, camera, root_name="target", name="late-finalizer.mkv")
    assert removal.process_one_removal(lambda: None)
    reopen(ctx)
    result = removal.public_removal(ctx.db, source.id, job["id"])
    assert result["status"] == "blocked" and result["reason"] == "archive_root_removal_changed"
    assert original_path.exists() and later_path.exists() and source.retired_at is None
    assert original.deleted_at is later.deleted_at is None and not ctx.cleanup_calls
    assert camera.recording_archive_root_id == source.id
    assert result["assignments"]["restored"] == [camera.id]


@pytest.mark.parametrize("write_failures", [1, 2])
def test_delete_recovers_transient_database_error_after_unlink_or_stops_before_next_file(setup, write_failures):
    ctx = setup
    camera = assign(ctx)
    source, destination = ctx.roots["target"], ctx.roots["source"]
    first, first_path = add_segment(ctx, camera, root_name="target", name="db-first.mkv")
    second, second_path = add_segment(ctx, camera, root_name="target", name="db-second.mkv")
    root_id, first_id, second_id = source.id, first.id, second.id
    job = removal.start_removal(ctx.db, root_id, choice(preview(ctx), destination.id, confirmed=True), ctx.owner)
    faults = []

    def fail_segment_update(_conn, _cursor, statement, _params, *_):
        if statement.startswith("UPDATE recording_segments SET") and "deleted_at" in statement and len(faults) < write_failures:
            assert not first_path.exists() and second_path.is_file()
            faults.append("unlink completed before the write error")
            raise RuntimeError("test database write failure")

    event.listen(ctx.engine, "before_cursor_execute", fail_segment_update)
    try:
        assert removal.process_one_removal(lambda: None)
    finally:
        event.remove(ctx.engine, "before_cursor_execute", fail_segment_update)
    reopen(ctx)
    assert len(faults) == write_failures
    assert camera.recording_archive_root_id == destination.id
    status = removal.public_removal(ctx.db, root_id, job["id"])
    operation = ctx.db.get(StorageOperation, job["id"])
    if write_failures == 1:
        assert status["status"] == "completed" and operation.status == "completed"
        assert operation.result["metadata_recovered_count"] == 1
        assert operation.result["segments_deleted"] == 2
        assert source.retired_at is not None
        assert not first_path.exists() and not second_path.exists()
        assert all(ctx.db.get(RecordingSegment, identifier).deleted_at for identifier in (first_id, second_id))
    else:
        assert status["status"] == "partial" and operation.status == "partial"
        assert status["reason"] == "metadata_update_failed_after_file_delete"
        assert source.retirement_status == "partial_deletion" and not ctx.cleanup_calls
        assert not first_path.exists() and second_path.is_file()
        assert all(ctx.db.get(RecordingSegment, identifier).deleted_at is None for identifier in (first_id, second_id))


@pytest.mark.parametrize("metadata_committed", [False, True])
def test_interrupted_delete_never_touches_remaining_files_until_new_confirmation(setup, metadata_committed):
    ctx = setup
    camera = assign(ctx)
    source, destination = ctx.roots["target"], ctx.roots["source"]
    first, first_path = add_segment(ctx, camera, root_name="target", name="before-crash.mkv")
    pending, pending_path = add_segment(ctx, camera, root_name="target", name="after-crash.mkv")
    old_preview = preview(ctx)
    job = removal.start_removal(ctx.db, source.id, choice(old_preview, destination.id, confirmed=True), ctx.owner)
    root_id, first_id, pending_id = source.id, first.id, pending.id
    source.retirement_status = "deleting"
    removal.start_deletion_progress(source, job["id"])
    operation = StorageOperation(
        id=job["id"], operation_type="archive_root_delete", actor_kind="user",
        actor_key=f"user:{ctx.owner.id}", actor_user_id=ctx.owner.id, idempotency_key=uuid.uuid4().hex,
        request_fingerprint="fixture", status="running", scope={"root_ids": [root_id]},
        lease_expires_at=database_now(ctx.db) + timedelta(minutes=5),
    )
    ctx.db.add(operation)
    ctx.db.commit()
    # Simulate a killed process immediately following unlink, on both sides of
    # the commit boundary. All paths belong to this isolated pytest root.
    first_path.unlink()
    if metadata_committed:
        storage._mark_root_segment_deleted(ctx.db, first, ctx.owner, now=database_now(ctx.db))
        removal.mark_deletion_progress(source, job["id"])
        ctx.db.commit()
    assert not removal.process_one_removal(lambda: None)
    with pytest.raises(HTTPException) as error:
        storage.delete_archive_root(root_id, storage.ArchiveRootDeleteRequest(confirm=True), ctx.db, ctx.owner)
    assert error.value.detail["error"] == "archive_root_removal_in_progress"
    reopen(ctx)
    operation.status = "blocked"
    operation.lease_expires_at = database_now(ctx.db) - timedelta(seconds=1)
    ctx.db.commit()
    assert removal.process_one_removal(lambda: None)
    reopen(ctx)
    result = removal.public_removal(ctx.db, root_id, job["id"])
    assert result["status"] == "partial" and result["reason"] == removal.INTERRUPTED_DELETE
    assert result["deletion"] == {"confirmed_deleted_count": int(metadata_committed),
                                  "remaining_count": 2 - int(metadata_committed), "requires_confirmation": True}
    assert camera.recording_archive_root_id == destination.id
    assert source.retirement_status == "partial_deletion"
    assert archive_root_public_status(source, include_path=True)["requires_delete_reconfirmation"]
    survivor = pending_path.read_bytes()
    assert ctx.db.get(RecordingSegment, pending_id).deleted_at is None
    assert not removal.process_one_removal(lambda: None)
    with pytest.raises(HTTPException) as error:
        storage.delete_archive_root(root_id, storage.ArchiveRootDeleteRequest(confirm=True), ctx.db, ctx.owner)
    assert error.value.detail["error"] == removal.INTERRUPTED_DELETE
    reopen(ctx)
    fresh = preview(ctx)
    assert fresh["requires_delete_reconfirmation"]
    assert old_preview["scope_hash"] != fresh["scope_hash"]
    assert fresh["recording_count"] == 2 - int(metadata_committed)
    assert pending_path.read_bytes() == survivor and not ctx.cleanup_calls
    restart = removal.start_removal(ctx.db, root_id, choice(fresh, destination.id, confirmed=True), ctx.owner)
    assert removal.process_one_removal(lambda: None)
    reopen(ctx)
    assert removal.public_removal(ctx.db, root_id, restart["id"])["status"] == "completed"
    assert removal.public_removal(ctx.db, root_id, job["id"])["deletion"] == result["deletion"]
    assert ctx.db.get(RecordingSegment, first_id).deleted_at is not None
    assert ctx.db.get(RecordingSegment, pending_id).deleted_at is not None and not pending_path.exists()
    assert camera.recording_archive_root_id == destination.id


def test_destination_loss_restores_only_removal_owned_assignments(setup, monkeypatch):
    ctx = setup
    untouched = assign(ctx, name="Still owned")
    manual = assign(ctx, name="Manually changed")
    source, destination, third = ctx.roots["target"], ctx.roots["source"], ctx.roots["third"]
    job = removal.start_removal(ctx.db, source.id, choice(preview(ctx), destination.id, move=True), ctx.owner)
    # Simulate the same field update made by either editor, away from the
    # temporary target and back to it. Equality of root ids is insufficient.
    camera_archive_placement.set_removal_assignment(manual)
    manual.recording_archive_root_id = third.id
    ctx.db.commit()
    manual.recording_archive_root_id = destination.id
    ctx.db.commit()
    monkeypatch.setattr(removal, "_selectable", lambda *_: False)
    assert removal.process_one_removal(lambda: None)
    reopen(ctx)
    status = removal.public_removal(ctx.db, source.id, job["id"])
    assert status["reason"] == "camera_archive_target_unavailable"
    assert status["assignments"] == {"redirected": [], "restored": [untouched.id],
                                      "unchanged": [manual.id], "restore_unavailable": []}
    assert untouched.recording_archive_root_id == source.id and manual.recording_archive_root_id == destination.id
    assert source.retirement_status is None and not ctx.cleanup_calls


def test_restore_does_not_assign_to_unavailable_source(setup, monkeypatch):
    ctx = setup
    camera = assign(ctx)
    source, destination = ctx.roots["target"], ctx.roots["source"]
    job = removal.start_removal(ctx.db, source.id, choice(preview(ctx), destination.id, move=True), ctx.owner)
    monkeypatch.setattr(removal, "_selectable", lambda *_: False)
    monkeypatch.setattr(removal, "archive_target_status", lambda *_: {"writable": False})
    assert removal.process_one_removal(lambda: None)
    reopen(ctx)
    status = removal.public_removal(ctx.db, source.id, job["id"])
    assert status["assignments"]["restore_unavailable"] == [camera.id]
    assert camera.recording_archive_root_id == destination.id


@pytest.mark.parametrize("retirement_outcome", ["completed", "blocked", "partial_cleanup", "partial_finalization"])
def test_root_move_uses_real_migration_and_covers_archived_camera_files(setup, monkeypatch, retirement_outcome):
    ctx = setup
    camera = assign(ctx)
    archived_camera = add_camera(ctx, name="Old lens", soft_deleted=True)
    first, first_path = add_segment(ctx, camera, root_name="target", content=b"present camera video")
    second, second_path = add_segment(ctx, archived_camera, root_name="target", content=b"archived camera video")
    source, destination = ctx.roots["target"], ctx.roots["third"]
    other, other_path = add_segment(ctx, camera, root_name="source", name="unchanged.mkv")
    job = removal.start_removal(ctx.db, source.id, choice(preview(ctx), destination.id, move=True), ctx.owner)
    assert removal.process_one_removal(lambda: None)
    reopen(ctx)
    plan = ctx.db.query(ArchiveMigrationPlan).one()
    assert plan.selected_camera_id is None and plan.source_root_id == source.id
    for _ in range(8):
        archive_migration._prepare_one_plan()
        reopen(ctx)
        if plan.status != "building":
            break
    assert plan.status == "ready" and plan.item_count == 2, (plan.reason_code, plan.excluded_summary, plan.blocker_summary)
    assert not ctx.cleanup_calls and first_path.exists() and second_path.exists()
    assert removal.process_one_removal(lambda: None)
    assert archive_migration._run_one_operation()
    reopen(ctx)
    assert plan.status == "completed"
    if retirement_outcome == "blocked":
        # The resolver's mount check sees the destination fail *after* the
        # migration committed both files, but before removal retires source.
        monkeypatch.setattr(removal, "_selectable", lambda *_: False)
    elif retirement_outcome == "partial_cleanup":
        def failed_cleanup(root, *, operation_id, **_):
            ctx.cleanup_calls.append((root.id, operation_id))
            return {"status": "failed", "cleanup_status": "failed_preflight",
                    "reason": "archive_root_cleanup_preflight_failed", "marker_removed": False}
        monkeypatch.setattr(setup_storage, "request_archive_root_cleanup", failed_cleanup)
    elif retirement_outcome == "partial_finalization":
        def failed_runtime_files(_db):
            raise OSError("Synthetic archive-root runtime manifest write failure")
        monkeypatch.setattr(storage, "write_archive_roots_runtime_files", failed_runtime_files)
    assert removal.process_one_removal(lambda: None)
    reopen(ctx)
    status = removal.public_removal(ctx.db, source.id, job["id"])
    assert status["status"] == ("partial" if retirement_outcome.startswith("partial_") else retirement_outcome)
    assert status["archive_move"]["moved_count"] == status["archive_move"]["planned_count"] == 2
    if retirement_outcome == "blocked":
        assert status["assignments"]["restored"] == [camera.id]
        assert source.retired_at is None and camera.recording_archive_root_id == source.id
    elif retirement_outcome.startswith("partial_"):
        assert source.retired_at is None and source.retirement_status == retirement_outcome
        assert ctx.cleanup_calls == [(source.id, job["id"])]
        assert removal.removal_request(source)["status"] == "partial"
        assert status["reason"] == ("archive_root_cleanup_preflight_failed" if retirement_outcome == "partial_cleanup"
                                    else "runtime_manifest_recovery_failed")
        assert source.retirement_cleanup_result["marker_removed"] == (retirement_outcome == "partial_finalization")
        assert status["assignments"]["redirected"] == status["assignments"]["restore_unavailable"] == [camera.id]
        assert camera.recording_archive_root_id == destination.id
        # Older receipts may still say queued although the committed root is
        # partial. A read after a worker restart cannot revive that operation.
        source.retirement_cleanup_result = {**source.retirement_cleanup_result,
            removal.REQUEST_KEY: {**removal.removal_request(source), "status": "queued"}}
        ctx.db.commit()
        assert not removal.process_one_removal(lambda: None)
        assert removal.public_removal(ctx.db, source.id, job["id"]) == status
    assert not first_path.exists() and not second_path.exists()
    assert all(record.archive_root_id == destination.id and record.deleted_at is None for record in (first, second))
    assert resolve_segment_file_path(ctx.db, first, require_exists=True).read_bytes() == b"present camera video"
    assert resolve_segment_file_path(ctx.db, second, require_exists=True).read_bytes() == b"archived camera video"
    assert other_path.exists() and other.archive_root_id == ctx.roots["source"].id


def test_partial_archive_move_never_falls_back_to_delete(setup):
    ctx = setup
    camera = assign(ctx)
    original, original_path = add_segment(ctx, camera, root_name="target")
    source = ctx.roots["target"]
    job = removal.start_removal(ctx.db, source.id, choice(preview(ctx), ctx.roots["source"].id, move=True), ctx.owner)
    assert removal.process_one_removal(lambda: None)
    reopen(ctx)
    plan = ctx.db.query(ArchiveMigrationPlan).one()
    plan.status = "partial"
    ctx.db.commit()
    assert removal.process_one_removal(lambda: None)
    reopen(ctx)
    assert removal.public_removal(ctx.db, source.id, job["id"])["status"] == "blocked"
    assert original_path.exists() and original.deleted_at is None and source.retired_at is None and not ctx.cleanup_calls
    assert camera.recording_archive_root_id == source.id


def test_installer_binding_is_rotated_before_default_root_can_retire(setup, monkeypatch):
    ctx = setup
    camera = add_camera(ctx, name="Implicit camera")
    initial, destination = ctx.roots["source"], ctx.roots["target"]
    assert camera.recording_archive_root_id is None
    job = removal.start_removal(ctx.db, initial.id, choice(preview(ctx, "source"), destination.id, move=True), ctx.owner)
    seen = []
    receipt = {"status": "idle"}
    monkeypatch.setattr(removal, "archive_root_activation_public_status", lambda: receipt)

    def activation(root_id, db, actor, *, operation_id):
        seen.append((root_id, actor.id, operation_id))
        receipt.update(status="running", operation_id=operation_id)
        return dict(receipt)

    monkeypatch.setattr(storage, "_schedule_archive_root_activation", activation)
    assert removal.process_one_removal(lambda: None)
    assert seen == [(destination.id, ctx.owner.id, f"base-{job['id']}")]
    assert not removal.process_one_removal(lambda: None)
    reopen(ctx)
    assert initial.retired_at is None and camera.recording_archive_root_id == destination.id and not ctx.cleanup_calls
    initial.is_active, destination.is_active = False, True
    ctx.db.commit()
    receipt.update(status="completed")
    assert removal.process_one_removal(lambda: None)
    reopen(ctx)
    assert initial.retired_at is not None and destination.is_active


def test_retiring_root_is_not_reassignable_while_waiting_for_an_open_file(setup):
    ctx = setup
    camera = assign(ctx)
    segment, path = add_segment(ctx, camera, root_name="target", status="writing")
    source = ctx.roots["target"]
    job = removal.start_removal(ctx.db, source.id, choice(preview(ctx), ctx.roots["source"].id, confirmed=True), ctx.owner)
    assert not removal.process_one_removal(lambda: None)
    reopen(ctx)
    assert removal.public_removal(ctx.db, source.id, job["id"])["status"] == "queued"
    assert camera_archive_placement.archive_target_status(source, ctx.roots["source"].id)["state"] == "removing"
    assert path.exists() and segment.deleted_at is None and not ctx.cleanup_calls
