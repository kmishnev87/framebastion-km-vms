from datetime import datetime

from sqlalchemy import event
from sqlalchemy.orm import Session

from app.db.session import Base
from app.models import ArchiveRoot, Camera, RecordingSegment, SystemSettings
from app.services import storage_monitoring, retention_automation
from test_schema_migration_runner_stage3_postgres import pg_session


def test_storage_and_retention_share_exact_facts_across_polls(pg_session):
    engine, _fixture_session = pg_session
    Base.metadata.create_all(engine)
    total_queries = []

    def track(_conn, _cursor, sql, *_rest):
        if "group by recording_segments.archive_root_id" in sql.lower():
            total_queries.append(sql)

    event.listen(engine, "before_cursor_execute", track)
    try:
        with Session(engine) as db:
            db.add(SystemSettings(id=1, timezone="UTC"))
            camera = Camera(name="Test", storage_folder_name="test", host="camera.invalid", port=554,
                            protocol="rtsp", retention_days=0, storage_quota_gb=1, enabled=False)
            db.add(camera)
            for path in ["a", "b"]:
                db.add(ArchiveRoot(id=path, root_path=f"/archive/{path}", label=path))
            db.flush()
            cid = camera.id
            start = datetime(2026, 11, 1)

            def row(name, root, *, status="finalized", size=0, owned="KM VMS", deleted=None, problem=None):
                return RecordingSegment(camera_id=cid, file_path=name, archive_root_id=root, started_at=start,
                    status=status, deleted_at=deleted, ownership=owned, source="recorder", size_bytes=size,
                    reconciliation_status=problem, reconciliation_checked_at=start)

            a = row("a", "a", size=2**30 + 11, problem="missing_file")
            b = row("b", "b", size=10, problem="missing_file")
            db.add_all([a, b, row("ready", "b", status="ready", size=200),
                        row("foreign", "a", owned="external"), row("deleted", "a", deleted=start),
                        row("writing", "b", status="writing", size=200)])
            db.commit()
            aid = a.id

        def status(db):
            return storage_monitoring._metadata_usage_aggregates(db, {cid: db.get(Camera, cid)})

        with Session(engine) as first:
            usage = status(first)
            assert usage["total_count"] == 3 and usage["total_bytes"] == 2**30 + 221
            assert (usage["deleted_rows"], usage["foreign_rows"]) == (1, 1)
            assert usage["camera_usage"][0]["reconciliation_status_counts"]["missing_file"] == 2
            assert retention_automation.retention_runtime_status(first)["quota_overage_bytes"] == 21
            assert len(total_queries) == 1
        with Session(engine) as second:
            assert status(second) == usage
            assert retention_automation.retention_runtime_status(second)["quota_overage_bytes"] == 21
            assert len(total_queries) == 1
            segment = second.get(RecordingSegment, aid)
            segment.archive_root_id = "b"
            segment.reconciliation_status = None
            segment.reconciliation_checked_at = datetime(2026, 11, 2)
            second.commit()
        with Session(engine) as after:
            facts = status(after)
            assert len(total_queries) == 2
            assert facts["roots"]["b"]["segments_count"] == 3
            assert facts["camera_usage"][0]["reconciliation_status_counts"]["missing_file"] == 1
            assert facts["last_reconciliation_at"] == datetime(2026, 11, 2)
            segment = after.get(RecordingSegment, aid)
            segment.deleted_at = datetime(2026, 11, 3)
            after.flush()
            assert status(after)["deleted_rows"] == 2
            after.rollback()
            assert status(after)["deleted_rows"] == 1
    finally:
        event.remove(engine, "before_cursor_execute", track)
