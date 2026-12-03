import hashlib
import io
import json
import uuid
from datetime import datetime, timedelta
from zipfile import ZIP_STORED, ZipFile

from app.models.recording import ArchiveExportJob, ArchiveExportPackageJob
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
        assert archive.testzip() is None and len(archive.infolist()) == 2
        assert all(entry.compress_type == ZIP_STORED for entry in archive.infolist())
        passport = json.loads(archive.read("passport.json"))
        first, available, bad = passport["cameras"]
        assert first["status"] == "no_recordings" and bad["error_code"] == "source_missing"
        assert available["status"] == "ready" and available["coverage"]["recorded_seconds"] == 4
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
