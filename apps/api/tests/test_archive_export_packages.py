import hashlib
import io
import json
import os
import subprocess
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from zipfile import ZIP_STORED, ZipFile

from app.models.recording import ArchiveExportJob, ArchiveExportPackageJob
from app.services import archive_exports, archive_export_queue
from test_archive_export_stage11 import api_db, client, add_user, add_camera, add_media_segment, add_segment, auth_headers
from test_archive_export_pro_queue import render_next, utc


def test_three_camera_package_with_one_missing_and_one_unreadable(client, api_db):
    db, root = api_db
    member, empty, missing = [add_camera(db, name=name) for name in ("Camera A", "Camera B", "Camera C")]
    actor = add_user(db)
    headers = auth_headers(actor)
    start = datetime(2026, 1, 1, 12)
    for offset in (1, 5):
        add_media_segment(db, member, started=start + timedelta(seconds=offset), seconds=2, name=f"part-{offset}.mkv", gop=1)
    add_segment(db, missing, started=start, seconds=2, write_file=False)
    selection = {"camera_ids": [empty.id, member.id, missing.id], "start_ts": utc(start), "end_ts": utc(start + timedelta(seconds=8))}
    preview = client.post("/archive/exports/package/preview", json=selection, headers=headers)
    assert preview.status_code == 200 and preview.json()["exportable_count"] == 2
    assert [row["status"] for row in preview.json()["items"]] == ["no_recordings", "queued", "queued"]
    assert preview.json()["items"][1]["recorded_seconds"] == 4
    assert all("source_ids" not in row for row in preview.json()["items"])

    payload = {**selection, "request_id": str(uuid.uuid4())}
    queued = client.post("/archive/exports/package", json=payload, headers=headers)
    assert queued.status_code == 200 and queued.json()["status"] == "queued"
    job = queued.json()["id"]
    assert client.post("/archive/exports/package", json=payload, headers=headers).json()["id"] == job
    assert db.query(ArchiveExportJob).count() == 0
    assert db.query(ArchiveExportPackageJob).count() == 1
    assert client.post("/archive/exports", headers=headers, json={"camera_id": member.id,
        "start_ts": selection["start_ts"], "end_ts": selection["end_ts"], "request_id": job,
        "background": True}).status_code == 409
    assert not client.get("/archive/exports?saved_only=true", headers=headers).json()["items"]

    render_next(db)
    result = client.get(f"/archive/exports/{job}", headers=headers).json()
    assert result["download_ready"] and result["output_container"] == "zip" and result["output_duration_seconds"] is None
    assert result["package"]["ready_count"] == result["package"]["without_recordings"] == result["package"]["failed_count"] == 1
    assert [row["id"] for row in client.get("/archive/exports?include_packages=true", headers=headers).json()["items"]] == [job]
    received = client.get(f"/archive/exports/{job}/download", headers=headers)
    assert received.status_code == 200 and received.headers["content-type"] == "application/zip"
    manifest = client.get(f"/archive/exports/{job}/manifest", headers=headers).json()
    assert manifest["output"]["sha256"] == hashlib.sha256(received.content).hexdigest()
    assert str(root) not in json.dumps(manifest)
    with ZipFile(io.BytesIO(received.content)) as archive:
        assert archive.testzip() is None and len(archive.infolist()) == 4
        assert "Chronology.html" in archive.namelist()
        assert all(entry.compress_type == ZIP_STORED for entry in archive.infolist())
        passport = json.loads(archive.read("passport.json"))
        first, available, bad = passport["cameras"]
        assert first["status"] == "no_recordings" and bad["error_code"] == "source_missing"
        assert available["status"] == "ready" and available["coverage"]["recorded_seconds"] == 4
        assert available["file"].endswith(".mp4")
        assert available["coverage"]["episodes"][1]["output_start_seconds"] == 2
        assert hashlib.sha256(archive.read(available["file"])).hexdigest() == available["sha256"]
    grant = client.post(f"/archive/exports/{job}/download-token", headers=headers).json()["media_token"]
    part = client.get(f"/archive/exports/{job}/file", params={"media_token": grant}, headers={"Range": "bytes=0-63"})
    assert part.status_code == 206 and part.content == received.content[:64]
    assert client.delete(f"/archive/exports/{job}?confirm=true", headers=headers).json()["deleted"]
    assert len(list((root / "archive").rglob("*.mkv"))) == 2


def test_package_rejects_empty_or_invalid_selection_even_without_ui(client, api_db):
    db, _ = api_db
    headers = auth_headers(add_user(db))
    camera = add_camera(db)
    second = add_camera(db, name="second")
    start = datetime(2026, 1, 1, 12)
    payload = {"camera_ids": [camera.id, second.id], "start_ts": utc(start), "end_ts": utc(start + timedelta(days=1))}
    preview = client.post("/archive/exports/package/preview", json=payload, headers=headers).json()
    assert preview["exportable_count"] == 0 and not preview["can_start"]
    assert client.post("/archive/exports/package", json=payload, headers=headers).json()["detail"] == "package_no_recordings"
    for ids in ([camera.id], [camera.id, camera.id], [True, second.id], list(range(1, 18))):
        assert client.post("/archive/exports/package", json={**payload, "camera_ids": ids}, headers=headers).status_code == 422
    assert client.post("/archive/exports/package", json={**payload, "end_ts": utc(start + timedelta(days=1, seconds=1))}, headers=headers).status_code == 413
    assert db.query(ArchiveExportJob).count() == 0


def test_timeline_zip_from_archived_mp4_cuts_is_default_and_verified(client, api_db, monkeypatch):
    db, root = api_db
    gate, yard, empty = [add_camera(db, name=name) for name in ("Gate", "Yard", "Empty")]
    actor = add_user(db)
    headers = auth_headers(actor)
    base = datetime(2026, 1, 1, 12)
    def color_cut(camera, offset, seconds, color, *, sound=False):
        name = f"part-{offset}.mkv"
        path = root / "archive" / "kmvms" / "recordings" / camera.storage_folder_name / name
        path.parent.mkdir(parents=True, exist_ok=True)
        command = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color=c={color}:size=64x64:rate=10:d={seconds}"]
        if sound:
            command += ["-f", "lavfi", "-i", "sine=frequency=340:sample_rate=48000", "-c:a", "aac", "-shortest"]
        command += ["-c:v", "libx264", "-threads", "1", "-preset", "ultrafast", str(path)]
        subprocess.run(command, check=True, timeout=30)
        add_segment(db, camera, started=base + timedelta(seconds=offset), seconds=seconds, write_file=False,
                    name=name, size=path.stat().st_size)

    for offset, color in [(1, "red"), (63, "lime"), (66, "lime")]:
        color_cut(gate, offset, 2, color)
    # Real mixed audio: the first slice has a track; the next does not.
    color_cut(yard, 0, 4, "blue", sound=True)
    color_cut(yard, 4, 2, "blue")
    monkeypatch.setattr(archive_exports, "EXPORT_RENDER_BATCH", 2)

    assert client.get("/archive/exports/limits", headers=headers).json()["portable_timeline_exports"] is True
    payload = {"camera_ids": [gate.id, yard.id, empty.id], "start_ts": utc(base), "end_ts": utc(base + timedelta(seconds=69)),
               "request_id": str(uuid.uuid4())}
    created = client.post("/archive/exports/package", json=payload, headers=headers)
    assert created.status_code == 200 and created.json()["status"] == "queued" and created.json()["can_cancel"]
    jid = created.json()["id"]
    assert not db.query(ArchiveExportPackageJob).filter_by(status="scheduled", id=jid).count()  # rollback worker predicate
    for mode in ("clips", "chronology"):
        again = client.post("/archive/exports/package", json={**payload, "mode": mode}, headers=headers)
        assert again.status_code == 200 and again.json()["id"] == jid
    assert client.post("/archive/exports/package", json={**payload, "title": "Different"}, headers=headers).status_code == 409
    assert client.post(f"/archive/exports/{jid}/generate", headers=headers).status_code == 409
    assert client.get("/archive/exports?saved_only=true&include_packages=true&status=queued", headers=headers).json()["items"][0]["id"] == jid

    render_next(db)
    result = client.get(f"/archive/exports/{jid}", headers=headers).json()
    assert result["download_ready"], result
    assert result["package"]["mode"] == "chronology" and result["package"]["ready_count"] == 2, result
    assert result["filename"].startswith("km-vms-chronology-")
    assert db.get(ArchiveExportPackageJob, jid).status == "done"  # readable by the previous runtime
    zip_file = client.get(f"/archive/exports/{jid}/download", headers=headers)
    assert zip_file.status_code == 200
    with ZipFile(io.BytesIO(zip_file.content)) as archive:
        assert archive.testzip() is None
        assert all(item.compress_type == ZIP_STORED for item in archive.infolist())
        passport = json.loads(archive.read("passport.json"))
        html = archive.read("Chronology.html").decode()
        assert len(archive.namelist()) == 5
        assert '<input type="file"' not in html and "Выбрать папку" not in html
        assert str(root) not in html
        embedded = html.split('<script id="case-passport" type="application/json">', 1)[1].split("</script>", 1)[0]
        assert [item["camera_id"] for item in json.loads(embedded)["cameras"]] == [gate.id, yard.id]
        assert passport["package_id"] == jid and passport["viewer_version"] == 1
        first, second, omitted = passport["cameras"]
        assert omitted["status"] == "no_recordings" and "file" not in omitted
        for item in (first, second):
            assert item["file"].startswith(f"video-{jid.replace('-', '')}/") and item["file"].endswith(".mp4")
            assert hashlib.sha256(archive.read(item["file"])).hexdigest() == item["sha256"]
        assert first["coverage"]["episodes"][1]["output_start_seconds"] == 2.0
        assert first["coverage"]["episodes"][1]["start_utc"] == utc(base + timedelta(seconds=63)).replace("+00:00", "Z")
        yard_output = root / "verified-audio.mp4"
        yard_output.write_bytes(archive.read(second["file"]))
        streams = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name", "-of", "json", str(yard_output)]))
        assert [stream["codec_name"] for stream in streams["streams"]] == ["h264", "aac"]
    assert client.delete(f"/archive/exports/{jid}?confirm=true", headers=headers).json()["deleted"]
    assert len(list((root / "archive").rglob("*.mkv"))) == 5
    if evidence := os.environ.get("KMVMS_PORTABLE_PROOF_DIR"):
        (Path(evidence) / "portable-from-queue.zip").write_bytes(zip_file.content)


def test_job_queued_before_upgrade_is_not_rewritten_into_a_different_package(client, api_db):
    db, _ = api_db
    first, second = [add_camera(db, name=name) for name in ("First", "Second")]
    start = datetime(2026, 1, 1, 12)
    add_media_segment(db, first, started=start, seconds=2, gop=1)
    headers = auth_headers(add_user(db))
    payload = {"camera_ids": [first.id, second.id], "start_ts": utc(start), "end_ts": utc(start + timedelta(seconds=3)),
               "request_id": str(uuid.uuid4())}
    jid = client.post("/archive/exports/package", json=payload, headers=headers).json()["id"]
    persisted = db.get(ArchiveExportPackageJob, jid)
    persisted.format_hint, persisted.status = None, "scheduled"
    db.commit()
    retry = client.post("/archive/exports/package", json={**payload, "mode": "chronology"}, headers=headers)
    assert retry.status_code == 200 and retry.json()["id"] == jid
    assert retry.json()["package"].get("mode") is None
    render_next(db)
    response = client.get(f"/archive/exports/{jid}/download", headers=headers)
    assert response.status_code == 200
    with ZipFile(io.BytesIO(response.content)) as archive:
        assert "Chronology.html" not in archive.namelist() and sum(name.endswith(".mkv") for name in archive.namelist()) == 1


def test_timeline_states_survive_cancel_retry_and_worker_recovery(client, api_db):
    db, _ = api_db
    first, second = [add_camera(db, name=name) for name in ("Camera 1", "Camera 2")]
    headers = auth_headers(add_user(db))
    base = datetime(2026, 1, 1, 12)
    add_segment(db, first, started=base)
    payload = {"camera_ids": [first.id, second.id], "start_ts": utc(base), "end_ts": utc(base + timedelta(seconds=60)), "mode": "chronology"}
    jid = client.post("/archive/exports/package", json=payload, headers=headers).json()["id"]
    assert client.post(f"/archive/exports/{jid}/cancel", headers=headers).json()["status"] == "cancelled"
    assert client.post(f"/archive/exports/{jid}/retry", headers=headers).json()["status"] == "queued"
    job = db.get(ArchiveExportPackageJob, jid)
    assert job.status == "pt_scheduled"
    job.status = "pt_rendering"
    db.commit()
    archive_export_queue.recover_interrupted(db)
    row = client.get(f"/archive/exports/{jid}", headers=headers).json()
    assert row["status"] == "interrupted" and row["can_retry"]
