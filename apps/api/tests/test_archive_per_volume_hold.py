"""Per-volume protection after a Recorder restart and a primary archive move."""
from sqlalchemy.orm import Session

from app.models import Camera, SystemSettings
from app.models.recording import ArchiveRoot
from app.services import ai_recording, recorder_runtime_status
from test_event_recording_profiles_postgres import archive_free_percent
from test_self_recovery_stage1374 import worker
from test_stage14_history_large_totals_postgres import history_database


def test_only_persisted_physical_volume_keeps_low_disk_hold(
    history_database, worker, archive_free_percent, monkeypatch, tmp_path,
):
    engine = history_database
    monkeypatch.setattr(worker, "engine", engine)
    new_default = worker.STORAGE_ROOT
    old = tmp_path / "previous-default"
    alias = tmp_path / "same-physical-volume"
    held_volume, available_volume = "pv1:" + "1" * 32, "pv1:" + "2" * 32
    for root in (old, alias):
        (root / worker.STORAGE_NAMESPACE).mkdir(parents=True)
    mounts = {"previous": old, "alias": alias}
    monkeypatch.setattr(worker, "mounted_secondary_root", lambda root_id, _mounts: mounts[root_id])
    assert not worker.secondary_low_disk_roots  # fresh Recorder instance

    with Session(engine) as db:
        db.add(SystemSettings(id=1, system_initialized=True, timezone="UTC", language="en",
                              recording_suspended_by_low_disk=True,
                              low_disk_suspended_physical_volume_id=held_volume))
        db.add_all([
            ArchiveRoot(id="new", label="New default", root_path=str(new_default), is_active=True, physical_identity=available_volume),
            ArchiveRoot(id="previous", label="Previous", root_path=str(old), is_active=False, physical_identity=held_volume),
            ArchiveRoot(id="alias", label="Alias", root_path=str(alias), is_active=False, physical_identity=held_volume),
        ])
        db.flush()
        for cid, assignment in ((1, None), (2, "previous"), (3, "alias")):
            db.add(Camera(id=cid, name=f"Fixture {cid}", storage_folder_name=f"fixture-{cid}",
                          protocol="rtsp", enabled=True, host="192.0.2.77", port=554,
                          recording_archive_root_id=assignment))
        db.commit()

        for root in (new_default, old, alias):
            archive_free_percent(root, 5)
        default, targets, failover = worker.archive_destinations()
        assert default == "new" and not failover and targets["new"].ready
        assert {name: targets[name].problem for name in mounts} == {
            name: "camera_archive_root_low_disk" for name in mounts
        }

        recorder_evidence = [dict(camera_id=1, heartbeat_current=True,
                                  confirmed_recording=True, camera_last_error="camera_archive_root_low_disk")]
        monkeypatch.setattr(recorder_runtime_status, "list_camera_recording_states", lambda *args, **kwargs: recorder_evidence)
        cameras = db.query(Camera).order_by(Camera.id).all()
        before = [row["runtime"]["actual_status"] for row in ai_recording.camera_rows(db, cameras)]
        assert before == ["recording", "storage_suspended", "storage_suspended"]

        for root in (old, alias):
            archive_free_percent(root, 9.5)
        assert all(target.ready for target in worker.archive_destinations()[1].values())
        system = db.get(SystemSettings, 1)
        system.recording_suspended_by_low_disk = False
        system.low_disk_suspended_physical_volume_id = None
        db.commit()
        assert all(row["runtime"]["actual_status"] != "storage_suspended" for row in ai_recording.camera_rows(db, cameras))
