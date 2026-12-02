import json
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.models.recording import ArchiveExportJob
from app.services import archive_export_queue as queue, archive_exports as exports
from test_archive_export_stage11 import api_db, client, add_user, add_camera, add_media_segment, add_segment, auth_headers


def utc(dt):
    return dt.replace(tzinfo=timezone.utc).isoformat()


def request(camera, start, end):
    return dict(camera_id=camera.id, start_ts=utc(start), end_ts=utc(end))


def submit(client, actor, payload, job_id=None):
    return client.post("/archive/exports", headers=auth_headers(actor), json={**payload, "background": True,
        "request_id": job_id or str(uuid.uuid4())})


def render_next(db):
    assert queue._process_next(db, sessionmaker(bind=db.get_bind(), expire_on_commit=False), threading.Event())
    db.expire_all()


@pytest.mark.parametrize("parts,expected", [([(2, 4)], 2), ([(1, 2), (4, 6)], 3)])
def test_pro_real_render_queue_date_gaps_and_receipt(client, api_db, parts, expected):
    db, root = api_db
    actor, other = add_user(db), add_user(db, username="other_export_admin")
    camera = add_camera(db)
    start = datetime(2026, 1, 1, 1)
    for i, (left, right) in enumerate(parts):
        add_media_segment(db, camera, started=start + timedelta(seconds=left), seconds=right-left,
                          color="testsrc", gop=1, name=f"clip-source-{i}.mkv")
    payload = request(camera, start, start + timedelta(seconds=8))
    headers = auth_headers(actor)
    preview = client.get("/archive/exports/preview", params=payload, headers=headers).json()
    assert preview["recorded_seconds"] == expected and preview["gap_seconds"] == 8 - expected
    assert len(preview["episodes"]) == len(parts)
    created = submit(client, actor, payload)
    assert created.status_code == 200 and created.json()["status"] == "queued"
    job_id = created.json()["id"]
    repeated = submit(client, actor, payload, job_id)
    assert repeated.json()["id"] == job_id and db.query(ArchiveExportJob).count() == 1
    assert submit(client, other, payload, job_id).status_code == 409
    assert client.post(f"/archive/exports/{job_id}/cancel", headers=auth_headers(other)).status_code == 404
    assert client.get("/archive/exports/activity", params={"ids": job_id}, headers=auth_headers(other)).json() == {"items": []}
    render_next(db)
    job = client.get(f"/archive/exports/{job_id}", headers=headers).json()
    assert job["download_ready"] and abs(job["output_duration_seconds"] - expected) < .2, job
    passport = client.get(f"/archive/exports/{job_id}/manifest", headers=headers).json()
    assert passport["coverage"]["recorded_seconds"] == expected
    assert passport["coverage"]["episodes"][0]["output_start_seconds"] == 0
    assert passport["coverage"]["episodes"][-1]["output_end_seconds"] == expected
    assert "start_local" in passport["coverage"]["episodes"][0]
    assert str(root) not in json.dumps(passport)
    if len(parts) > 1:
        clip = Path(settings.storage_exports) / db.get(ArchiveExportJob, job_id).internal_output_path
        data = subprocess.run(["ffprobe", "-v", "error", "-show_chapters", "-of", "json", str(clip)],
                              capture_output=True, check=True).stdout
        assert [float(chapter["start_time"]) for chapter in json.loads(data)["chapters"]] == [0, 1]
    download = client.get(f"/archive/exports/{job_id}/download", headers=headers)
    assert download.status_code == 200 and len(download.content) == job["output_size_bytes"]
    assert client.get("/archive/exports/activity", params={"ids": job_id}, headers=headers).json()["items"][0]["download_ready"]


def test_pro_preview_does_not_open_files_and_corruption_is_not_a_gap(client, api_db, monkeypatch):
    db, _ = api_db
    actor, camera = add_user(db), add_camera(db)
    start = datetime(2026, 1, 1, 1)
    payload = request(camera, start, start + timedelta(hours=24))
    assert client.get("/archive/exports/preview", params=payload, headers=auth_headers(actor)).json()["recorded_seconds"] == 0
    assert submit(client, actor, payload).status_code == 404
    segment = add_segment(db, camera, started=start+timedelta(seconds=30), seconds=2, write_file=False)
    with monkeypatch.context() as patch:
        patch.setattr(exports, "resolve_segment_file_path", lambda *_args, **_kw: pytest.fail("preview must not open recordings"))
        assert client.get("/archive/exports/preview", params=payload, headers=auth_headers(actor)).json()["recorded_seconds"] == 2
        created = submit(client, actor, payload)
    assert created.status_code == 200, created.text
    render_next(db)
    assert db.get(ArchiveExportJob, created.json()["id"]).error_code == "source_missing"
    segment.integrity_status = "corrupted_file"
    db.commit()
    assert client.get("/archive/exports/preview", params=payload, headers=auth_headers(actor)).status_code == 409
    assert submit(client, actor, payload).status_code == 409


def test_pro_fifo_cancel_restart_and_retry_reuse_the_job(client, api_db, monkeypatch):
    db, _ = api_db
    actor, camera = add_user(db), add_camera(db)
    start = datetime(2026, 1, 1, 1)
    segment = add_segment(db, camera, started=start, seconds=15)
    payload = request(camera, start, start + timedelta(seconds=15))
    headers = auth_headers(actor)
    first, second = [submit(client, actor, payload).json()["id"] for _ in range(2)]
    assert client.post(f"/archive/exports/{first}/cancel", headers=headers).json()["status"] == "cancelled"
    assert client.post(f"/archive/exports/{first}/retry", headers=headers).json()["id"] == first
    assert db.query(ArchiveExportJob).count() == 2
    def expect_second(*_args):
        assert db.get(ArchiveExportJob, second).status == exports.EXPORT_STATUS_RENDERING
        db.query(ArchiveExportJob).filter_by(id=second).update({ArchiveExportJob.status: exports.EXPORT_STATUS_CANCELLING})
        db.commit()
        raise RuntimeError("export_cancelled")
    monkeypatch.setattr(exports, "_render_plan", expect_second)
    render_next(db)
    assert db.get(ArchiveExportJob, second).status == "cancelled"
    assert (Path(settings.storage_root) / segment.relative_path).is_file()
    first_row = db.get(ArchiveExportJob, first)
    first_row.status = exports.EXPORT_STATUS_RENDERING
    db.commit()
    temp = Path(settings.storage_exports) / exports.EXPORT_TEMP_DIR / f"stage11_stage2_{first}_stale"
    temp.mkdir(parents=True)
    (temp / "partial.mkv").write_bytes(b"not a saved clip")
    queue.recover_interrupted(db)
    assert first_row.status == "interrupted" and not temp.exists()
    assert client.post(f"/archive/exports/{first}/retry", headers=headers).json()["status"] == "queued"


def test_pro_86400_one_second_intervals_and_resource_bounds():
    start = datetime(2026, 1, 1, 1)
    interval = [start + timedelta(seconds=offset) for offset in range(86401)]
    plan = exports._coverage_plan(start, interval[-1], list(zip(interval, interval[1:])))
    assert len(plan) == 86400 < exports.MAX_SOURCE_SEGMENTS
    assert exports._coverage_details(start, interval[-1], ((a, b) for _, a, b in plan))[0] == 86400
    assert exports.EXPORT_SOURCE_BATCH < 1000 and exports.EXPORT_RENDER_BATCH < exports.EXPORT_SOURCE_BATCH


def test_pro_exact_examples_and_timezone_ceiling():
    start = datetime(2026, 1, 1, 1)
    at = lambda minutes: start + timedelta(minutes=minutes)
    for intervals, seconds in (([(60,120)], 3600), ([(30,60),(90,150)],5400)):
        recorded, episodes, gaps = exports._coverage_details(start, at(180), [(at(a),at(b)) for a,b in intervals])
        assert recorded == seconds and recorded + sum(gap["seconds"] for gap in gaps) == 10800
        if len(episodes) == 2:
            assert episodes[1]["output_start_seconds"] == 1800
    assert exports.validate_export_range(datetime.fromisoformat("2026-03-07T18:00:00-05:00"),
                                         datetime.fromisoformat("2026-03-08T19:00:00-04:00"))[2] == 86400


def test_pro_cancelling_stops_a_real_running_media_process(tmp_path, monkeypatch):
    marker = tmp_path / "writer-completed"
    monkeypatch.setattr(exports, "media_process", lambda _args, **_kw: ([sys.executable, "-c",
        "import pathlib,sys,time; time.sleep(8); pathlib.Path(sys.argv[1]).touch()", str(marker)], {}))
    class Control:
        count = 0
        def check(self):
            self.count += 1
            if self.count > 1:
                raise RuntimeError("export_cancelled")
    token = exports._RENDER_CONTROL.set(Control())
    start = time.monotonic()
    try:
        with pytest.raises(RuntimeError, match="export_cancelled"):
            exports._run_media_tool(["ffmpeg"], output_file=tmp_path / "clip.mkv")
    finally:
        exports._RENDER_CONTROL.reset(token)
    assert time.monotonic() - start < 4 and not marker.exists()
