import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, event, update
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import settings
from app.db.session import Base
from app.models.camera import Camera
from app.models.recording import RecordingJob, RecordingSegment
from app.models.storage_operation import StorageOperation, StorageWorkSignal
from app.models.system_settings import SystemSettings
from app.models.user import User
from app.routers import recordings as recordings_router
from app.services import recorder_diagnostics
from app.services.recording_storage import (
    DEFAULT_ARCHIVE_ROOT_ID,
    ROOT_RESOLUTION_RESOLVED,
    ensure_archive_roots,
)


def actor():
    return SimpleNamespace(id=1, username="stage21_user", role="owner", is_active=True)


@pytest.fixture
def db():
    tmp = tempfile.TemporaryDirectory(prefix="stage13_5_2_1_")
    root = Path(tmp.name)
    original_storage_root = settings.storage_root
    settings.storage_root = str(root / "archive")
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    session = Session()
    session.add(
        User(
            id=1,
            username="stage21_user",
            full_name="Stage 13.5 test owner",
            password_hash="unused",
            role="owner",
            is_active=True,
        )
    )
    session.add(
        SystemSettings(
            system_initialized=True,
            timezone="Asia/Yekaterinburg",
            language="ru",
            storage_path=settings.storage_root,
            recording_format="mkv",
        )
    )
    session.commit()
    ensure_archive_roots(session)
    try:
        yield session
    finally:
        session.close()
        settings.storage_root = original_storage_root
        tmp.cleanup()


def add_camera(db, name="stage21_camera"):
    camera = Camera(
        name=name,
        storage_folder_name=name,
        enabled=True,
        protocol="rtsp",
        host="127.0.0.1",
        port=554,
        recording_mode="always",
        default_live_stream="main",
        default_record_stream="main",
        retention_days=1,
        storage_quota_gb=50,
    )
    db.add(camera)
    db.commit()
    db.refresh(camera)
    return camera


def add_segment(db, camera, index):
    started_at = datetime(2026, 5, 18, 10, 0, 0) + timedelta(minutes=index)
    rel = f"kmvms/recordings/{camera.storage_folder_name}/segment-{index:03d}.mkv"
    segment = RecordingSegment(
        camera_id=camera.id,
        camera_name_snapshot=camera.name,
        camera_folder_snapshot=camera.storage_folder_name,
        file_path=str(Path(settings.storage_root) / rel),
        relative_path=rel,
        started_at=started_at,
        ended_at=started_at + timedelta(minutes=5),
        duration_sec=300,
        size_bytes=100 + index,
        stream_type="main",
        status="finalized",
        ownership="KM VMS",
        source="recorder",
        archive_root_id=DEFAULT_ARCHIVE_ROOT_ID,
        archive_root_resolution_status=ROOT_RESOLUTION_RESOLVED,
        archive_root_resolved_at=datetime.utcnow(),
        storage_namespace="kmvms/recordings",
        container_format="mkv",
        file_extension=".mkv",
        mime_type="video/x-matroska",
        finalized_at=started_at + timedelta(minutes=5),
    )
    db.add(segment)
    db.commit()
    db.refresh(segment)
    return segment


def add_active_job(db, camera):
    job = RecordingJob(
        id="stage13_5_2_1_active_job",
        camera_id=camera.id,
        camera_name_snapshot=camera.name,
        camera_folder_snapshot=camera.storage_folder_name,
        state="recording",
        source_stream="main",
        started_at=datetime(2026, 5, 18, 8, 0, 0),
        ownership="KM VMS",
        source="recorder",
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def test_recordings_page_load_verifies_only_returned_page_not_full_archive(db, monkeypatch):
    camera = add_camera(db)
    segments = [add_segment(db, camera, index) for index in range(125)]
    expected_page_paths = {segment.relative_path for segment in segments[-30:]}
    checked_paths = []
    snapshots = set()

    def page_scoped_file_check(segment, *, snapshot):
        checked_paths.append(segment.relative_path)
        snapshots.add(snapshot)
        if segment.relative_path not in expected_page_paths:
            raise AssertionError("recordings list must not check off-page archive files")
        return Path(settings.storage_root) / segment.relative_path, True, None

    monkeypatch.setattr(recordings_router, "segment_file_resolution", page_scoped_file_check)

    payload = recordings_router.list_recordings(
        camera=None,
        date=None,
        from_ts=None,
        to_ts=None,
        limit=30,
        offset=0,
        sort_by="created_at",
        sort_dir="desc",
        db=db,
        current_user=actor(),
    )

    assert len(payload["items"]) == 30
    assert payload["pagination"]["limit"] == 30
    assert payload["pagination"]["offset"] == 0
    assert payload["pagination"]["total_count"] == 125
    assert payload["pagination"]["has_more"] is True
    assert payload["summary"]["count"] == 125
    assert len(checked_paths) == 30
    assert len(snapshots) == 1
    assert set(checked_paths) == expected_page_paths
    assert {item["availability_status"] for item in payload["items"]} == {"available"}
    assert {item["available"] for item in payload["items"]} == {True}


def test_recordings_followup_page_omits_inventory_aggregate(db, monkeypatch):
    camera = add_camera(db)
    for index in range(31):
        add_segment(db, camera, index)
    probes = []
    def file_check(row, *, snapshot):
        probes.append(row.id)
        return Path(settings.storage_root) / row.relative_path, True, None

    monkeypatch.setattr(recordings_router, "segment_file_resolution", file_check)
    monkeypatch.setattr(recordings_router, "recording_summary",
                        lambda *_: pytest.fail("page-only requests must not aggregate the archive"))
    page = recordings_router.list_recordings(db=db, current_user=actor(), limit=15, offset=15,
                                             include_summary=False)
    assert len(probes) == len(page["items"]) == 15
    assert page["summary"] is page["pagination"]["total_count"] is None
    assert page["pagination"]["has_more"]


def test_recordings_catalog_detects_external_deletion_and_size_changes_even_on_unchanged_page(db, monkeypatch):
    camera = add_camera(db)
    for index in range(95):
        add_segment(db, camera, index)
    db.commit()
    monkeypatch.setattr(recordings_router, "segment_file_resolution", lambda row, **_:
                        (Path(settings.storage_root) / row.relative_path, True, None))
    aggregates = []
    original = recordings_router.recording_summary
    monkeypatch.setattr(recordings_router, "recording_summary",
                        lambda session, query: (aggregates.append(1), original(session, query))[1])

    def read(offset=0, previous=None):
        kwargs = {"include_summary": False, "summary_revision": previous["summary_revision"]} if previous else {}
        return recordings_router.list_recordings(
            db=db, current_user=actor(), limit=30, offset=offset, **kwargs,
        )

    first = read()
    assert first["summary"]["count"] == 95 and len(aggregates) == 1
    old_page = read(offset=30, previous=first)
    assert old_page["summary_revision"] == first["summary_revision"]
    assert old_page["summary"] is None and old_page["pagination"]["has_more"] and len(aggregates) == 1

    with sessionmaker(bind=db.get_bind())() as other:
        for segment in other.query(RecordingSegment).order_by(RecordingSegment.started_at).limit(25):
            segment.status = "deleted"
            segment.deleted_at = datetime.utcnow()
        other.commit()
    page = read(offset=30, previous=first)
    assert page["summary"]["count"] == 70 and page["pagination"]["total_count"] == 70
    assert page["pagination"]["returned_count"] == old_page["pagination"]["returned_count"] == 30
    assert page["pagination"]["has_more"] is old_page["pagination"]["has_more"] is True
    assert [item["recording_ref"] for item in page["items"]] == [item["recording_ref"] for item in old_page["items"]]
    assert page["summary_revision"] != first["summary_revision"] and len(aggregates) == 2

    with sessionmaker(bind=db.get_bind())() as other:
        row = other.query(RecordingSegment).filter_by(status="finalized").first()
        row.size_bytes += 1024
        other.commit()
    size_change = read(offset=30, previous=page)
    assert size_change["summary"]["count"] == 70 and len(aggregates) == 3
    assert size_change["summary"]["size_bytes"] == page["summary"]["size_bytes"] + 1024

    with sessionmaker(bind=db.get_bind())() as other:
        row = other.query(RecordingSegment).filter_by(status="finalized").first()
        row.status = "deleted"
        other.flush()
        other.rollback()
    assert read(offset=30, previous=size_change)["summary"] is None
    assert len(aggregates) == 3


def test_recordings_summary_revision_is_scoped_to_camera_and_utc_days(db, monkeypatch):
    first, second = add_camera(db, "scope-a"), add_camera(db, "scope-b")
    camera_id = first.id
    # In UTC+5 this starts on May 18. It belongs to the prior UTC bucket.
    visible = add_segment(db, first, -780)
    assert visible.started_at == datetime(2026, 5, 17, 21)
    monkeypatch.setattr(recordings_router, "segment_file_resolution", lambda row, **_:
                        (Path(settings.storage_root) / row.relative_path, True, None))
    aggregates = []
    original = recordings_router.recording_summary
    monkeypatch.setattr(recordings_router, "recording_summary",
                        lambda session, query: (aggregates.append(1), original(session, query))[1])

    def read(previous=None, **filters):
        filters.setdefault("date", "2026-05-18")
        return recordings_router.list_recordings(
            db=db, current_user=actor(), limit=15, camera_id=camera_id,
            include_summary=previous is None, summary_revision=previous, **filters,
        )

    initial = read()
    revision = initial["summary_revision"]
    assert initial["summary"]["count"] == 1
    add_segment(db, second, 1)
    add_segment(db, first, 1441)
    for _ in range(2):
        page = read(revision)
        assert page["summary"] is None and page["summary_revision"] == revision
    assert len(aggregates) == 1

    db.refresh(visible)
    visible.size_bytes = 256
    db.commit()
    refreshed = read(revision)
    assert refreshed["summary"]["size_bytes"] == 256 and len(aggregates) == 2
    db.refresh(visible)
    visible.started_at = datetime(2026, 5, 19, 10)
    db.commit()
    moved = read(refreshed["summary_revision"])
    assert moved["summary"]["count"] == 0 and len(aggregates) == 3

    # The unfenced legacy writer reopens global invalidation, even before a
    # scoped writer resynchronizes the catalog and stamps the broad epoch.
    db.execute(update(StorageWorkSignal).where(StorageWorkSignal.signal_type == "recordings_catalog_revision",
               StorageWorkSignal.scope_key == "catalog").values(revision=StorageWorkSignal.revision + 1))
    db.commit()
    legacy = read(moved["summary_revision"])
    assert legacy["summary"]["count"] == 0 and len(aggregates) == 4
    add_segment(db, second, 4)
    synchronized = read(legacy["summary_revision"])
    assert synchronized["summary"]["count"] == 0 and len(aggregates) == 5


def test_idle_archive_workers_use_only_reads_and_never_claim_worker_lease(db, monkeypatch, caplog):
    from app.services import archive_integrity, archive_migration

    engine = db.get_bind()
    session_factory = sessionmaker(bind=engine, autoflush=False)
    monkeypatch.setattr(archive_integrity, "SessionLocal", session_factory)
    monkeypatch.setattr(archive_migration, "SessionLocal", session_factory)
    clock = [0]

    class Stop:
        def wait(self, delay):
            clock[0] += 1
            return clock[0] > 8

    monkeypatch.setattr(archive_migration, "_worker_stop", Stop())
    monkeypatch.setattr(archive_migration, "wait_for_work", lambda _wake, stop, delay: (stop.wait(delay), False))
    monkeypatch.setattr(archive_migration.time, "monotonic", lambda: clock[0])
    statements = []
    def record_statement(_conn, _cursor, sql, *_args):
        statements.append(sql.strip().split(maxsplit=1)[0].upper())
    def record_commit(_conn):
        statements.append("COMMIT")

    event.listen(engine, "before_cursor_execute", record_statement)
    event.listen(engine, "commit", record_commit)
    try:
        for i in range(8):
            assert archive_integrity.run_integrity_worker_once(maintenance=i == 0) is False
        archive_migration._worker_loop()
        assert statements and set(statements) == {"SELECT"}
        assert len(statements) <= 30
        assert "Archive migration cycle interrupted" not in caplog.text
    finally:
        event.remove(engine, "before_cursor_execute", record_statement)
        event.remove(engine, "commit", record_commit)


def test_archive_worker_wakes_only_for_its_committed_queue_items(db, monkeypatch):
    from app.services import archive_worker_wake as wake
    from app.services.migration_contracts import MIGRATION_OPERATION_TYPE

    migration, integrity = Event(), Event()
    monkeypatch.setattr(wake, "migration_wake", migration)
    monkeypatch.setattr(wake, "integrity_wake", integrity)

    def queue(kind):
        db.add(StorageOperation(id=kind, actor_kind="system", actor_key="local-test", operation_type=kind,
                                idempotency_key=kind, request_fingerprint="a" * 64, status="queued"))
        db.flush()
        assert not migration.is_set() and not integrity.is_set()

    queue(MIGRATION_OPERATION_TYPE)
    db.rollback()
    assert wake.wait_for_work(migration, Event(), 0) == (False, False)
    queue(MIGRATION_OPERATION_TYPE)
    db.commit()
    assert wake.wait_for_work(migration, Event(), 0) == (False, True)
    assert not integrity.is_set()
    queue("integrity_review_batch")
    db.commit()
    assert wake.wait_for_work(integrity, Event(), 0) == (False, True)
    assert not migration.is_set()
    queue("retention_cleanup")
    db.commit()
    assert not migration.is_set() and not integrity.is_set()


def test_recordings_page_serializes_available_missing_and_error_truthfully(db, monkeypatch):
    camera = add_camera(db)
    add_segment(db, camera, 1)
    add_segment(db, camera, 2)
    add_segment(db, camera, 3)

    def mixed_file_check(segment, *, snapshot):
        file_path = Path(settings.storage_root) / segment.relative_path
        if segment.relative_path.endswith("segment-003.mkv"):
            return file_path, True, None
        if segment.relative_path.endswith("segment-002.mkv"):
            return file_path, False, "missing_file"
        return file_path, False, "verification_error"

    monkeypatch.setattr(recordings_router, "segment_file_resolution", mixed_file_check)

    payload = recordings_router.list_recordings(
        camera=None,
        date=None,
        from_ts=None,
        to_ts=None,
        limit=15,
        offset=0,
        sort_by="created_at",
        sort_dir="desc",
        db=db,
        current_user=actor(),
    )

    by_file = {item["filename"]: item for item in payload["items"]}
    assert by_file["segment-003.mkv"]["availability_status"] == "available"
    assert by_file["segment-003.mkv"]["available"] is True
    assert by_file["segment-002.mkv"]["availability_status"] == "missing"
    assert by_file["segment-002.mkv"]["available"] is False
    assert by_file["segment-001.mkv"]["availability_status"] == "error"
    assert by_file["segment-001.mkv"]["available"] is False
    assert all(str(settings.storage_root) not in str(item) for item in payload["items"])


def test_recordings_limit_is_clamped_to_safe_max(db):
    camera = add_camera(db)
    for index in range(105):
        add_segment(db, camera, index)

    payload = recordings_router.list_recordings(
        camera=None,
        date=None,
        from_ts=None,
        to_ts=None,
        limit=1000,
        offset=0,
        sort_by="created_at",
        sort_dir="desc",
        db=db,
        current_user=actor(),
    )

    assert len(payload["items"]) == 100
    assert payload["pagination"]["limit"] == 100
    assert payload["pagination"]["total_count"] == 105


def test_recordings_supported_page_sizes_and_unsupported_limit_are_bounded(db, monkeypatch):
    camera = add_camera(db)
    for index in range(120):
        add_segment(db, camera, index)

    checked_paths = []

    def counted_file_check(segment, *, snapshot):
        checked_paths.append(segment.relative_path)
        return Path(settings.storage_root) / segment.relative_path, True, None

    monkeypatch.setattr(recordings_router, "segment_file_resolution", counted_file_check)

    for limit in (15, 30, 50, 100):
        checked_paths.clear()
        payload = recordings_router.list_recordings(
            camera=None,
            date=None,
            from_ts=None,
            to_ts=None,
            limit=limit,
            offset=limit,
            sort_by="created_at",
            sort_dir="desc",
            db=db,
            current_user=actor(),
        )
        expected_returned = min(limit, 120 - limit)
        assert payload["pagination"]["limit"] == limit
        assert len(payload["items"]) == expected_returned
        assert len(checked_paths) == expected_returned

    checked_paths.clear()
    payload = recordings_router.list_recordings(
        camera=None,
        date=None,
        from_ts=None,
        to_ts=None,
        limit=20,
        offset=0,
        sort_by="created_at",
        sort_dir="desc",
        db=db,
        current_user=actor(),
    )
    assert payload["pagination"]["limit"] == 30
    assert len(payload["items"]) == 30
    assert len(checked_paths) == 30


def test_recorder_summary_does_not_call_storage_or_retention_diagnostics(db, monkeypatch):
    add_camera(db)

    monkeypatch.setattr(
        recorder_diagnostics,
        "build_storage_monitoring_summary",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("storage diagnostics must not run")),
    )
    monkeypatch.setattr(
        recorder_diagnostics,
        "retention_diagnostics",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("retention diagnostics must not run")),
    )

    payload = recorder_diagnostics.build_recorder_summary(db)

    assert payload["summary_contract"] == "lightweight_recorder_ui_status"
    assert "storage_state" not in payload
    assert "retention_status" not in payload
    assert isinstance(payload["camera_recording_states"], list)


def test_manual_delete_allows_finalized_segment_from_still_active_recording_job(db):
    camera = add_camera(db)
    job = add_active_job(db, camera)
    segment = add_segment(db, camera, 1)
    segment.job_id = job.id
    file_path = Path(settings.storage_root) / segment.relative_path
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_bytes(b"finalized-video")
    db.add(segment)
    db.commit()

    result = recordings_router.delete_recording(
        path=segment.relative_path,
        db=db,
        current_user=actor(),
    )
    db.refresh(segment)

    assert result["deleted_count"] == 1
    assert result["skipped_count"] == 0
    assert segment.status == "deleted"
    assert not file_path.exists()


def test_single_delete_reports_skipped_as_conflict_not_false_success(db):
    camera = add_camera(db)
    segment = add_segment(db, camera, 2)
    Path(settings.storage_root, "kmvms", "recordings").mkdir(parents=True, exist_ok=True)

    with pytest.raises(HTTPException) as exc:
        recordings_router.delete_recording(
            path=segment.relative_path,
            db=db,
            current_user=actor(),
        )

    assert exc.value.status_code == 409
    assert exc.value.detail["skipped_count"] == 1
    assert exc.value.detail["items"][0]["reason"] == "file_missing"
