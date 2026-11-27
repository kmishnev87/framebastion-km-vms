"""Regression checks for disk admission, resume, B-frames and manifest sources."""

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier, Event, Lock
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.models.recording import ArchiveExportJob, RecordingSegment
from app.services import archive_exports as exports, recording_retention
from test_archive_export_stage11 import (
    add_camera, add_media_segment, add_segment, add_user, api_db, auth_headers, client, create_done_export,
)
from test_archive_root_removal import assign, setup, stage4104, stage4104_postgres
from test_stage13_5_4_10_4_archive_migration import add_segment as add_root_segment


def _submit(client, actor, camera, start, end):
    response = client.post("/archive/exports", headers=auth_headers(actor), json={
        "camera_id": camera.id,
        "start_ts": start.replace(tzinfo=timezone.utc).isoformat(),
        "end_ts": end.replace(tzinfo=timezone.utc).isoformat(),
    })
    assert response.status_code == 200, response.text
    return response.json()["id"]


def _generate(client, actor, identifier, *, resume=False):
    response = client.post(f"/archive/exports/{identifier}/generate", headers=auth_headers(actor),
                           params={"resume": resume})
    assert response.status_code == 200, response.text
    return response.json()


def _media(*args):
    return subprocess.run(args, check=True, capture_output=True, timeout=30).stdout


def test_resume_reclaims_only_this_export_before_checking_space(client, api_db, monkeypatch):
    db, _ = api_db
    admin, camera = add_user(db), add_camera(db)
    start = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0) - timedelta(minutes=10)
    segment = add_media_segment(db, camera, started=start, seconds=3)
    source = Path(settings.storage_root) / segment.relative_path
    original = source.read_bytes()
    identifier = _submit(client, admin, camera, start + timedelta(seconds=.2), start + timedelta(seconds=2.8))
    db.get(ArchiveExportJob, identifier).status = "running"
    db.commit()

    temp_root = Path(settings.storage_exports) / exports.EXPORT_TEMP_DIR
    leftover = temp_root / f"stage11_stage2_{identifier}_interrupted"
    other = temp_root / "stage11_stage2_another_export_previous"
    for folder in (leftover, other):
        folder.mkdir(parents=True)
        (folder / "part_000.mkv").write_bytes(b"interrupted test export")
    measurements = []

    def free_space(_path):
        measurements.append(leftover.exists())
        return SimpleNamespace(free=exports.EXPORT_FREE_SPACE_RESERVE_BYTES - 1 if leftover.exists() else 1024**3)

    monkeypatch.setattr(exports.shutil, "disk_usage", free_space)
    job = _generate(client, admin, identifier, resume=True)
    assert job["status"] == "done", job
    assert measurements and not any(measurements) and not leftover.exists()
    assert (other / "part_000.mkv").read_bytes() == b"interrupted test export"
    assert source.read_bytes() == original


@pytest.mark.parametrize("container,fast_failure", [
    ("mkv", None), ("mp4", None), ("mkv", "tail-timeout"), ("mkv", "tail-invalid"), ("mkv", "concat-timeout"),
])
def test_whole_h264_bframes_join_without_time_shift_or_lost_frames(client, api_db, tmp_path, monkeypatch,
                                                                container, fast_failure):
    db, _ = api_db
    admin, camera = add_user(db), add_camera(db)
    start = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0) - timedelta(minutes=10)
    originals = {}
    for index, color in enumerate(("blue", "yellow")):
        name = f"seam-{index}.{container}"
        target = Path(settings.storage_root) / "kmvms/recordings" / camera.storage_folder_name / name
        target.parent.mkdir(parents=True, exist_ok=True)
        _media("ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color={color}:s=64x64:r=10:d=3",
               "-c:v", "libx264", "-threads", "1", "-bf", "2", "-y", str(target))
        originals[target] = target.read_bytes()
        segment = add_segment(db, camera, started=start + timedelta(seconds=index * 3), seconds=3,
                              write_file=False, name=name, size=len(originals[target]))
        segment.container_format = container
        segment.file_extension = f".{container}"
        db.commit()

    failures = []
    if fast_failure:
        run_tool = exports._run_media_tool

        def interrupt(args, **kwargs):
            tail_check = args[0] == "ffprobe" and "-read_intervals" in args
            direct_join = args[0] == "ffmpeg" and "-protocol_whitelist" in args
            if ((fast_failure.startswith("tail-") and tail_check)
                    or (fast_failure == "concat-timeout" and direct_join)):
                failures.append(fast_failure)
                if fast_failure == "tail-invalid":
                    return subprocess.CompletedProcess(args, 1, b"", b"test: edge inspection unavailable")
                raise subprocess.TimeoutExpired(args[0], kwargs.get("timeout", 20))
            return run_tool(args, **kwargs)

        monkeypatch.setattr(exports, "_run_media_tool", interrupt)

    identifier = _submit(client, admin, camera, start, start + timedelta(seconds=6))
    job = _generate(client, admin, identifier)
    assert job["status"] == "done", job
    assert len(failures) == (1 if fast_failure else 0)
    db.expire_all()
    output = Path(settings.storage_exports) / db.get(ArchiveExportJob, identifier).internal_output_path
    receipt = json.loads(output.with_suffix(".render.json").read_bytes())
    assert receipt["mode"] == "copy"
    base = f"/archive/exports/{identifier}"
    passport = client.post(base + "/manifest", headers=auth_headers(admin))
    assert passport.status_code == 200, passport.text
    assert passport.json()["output"]["duration_seconds"] == pytest.approx(6, abs=.01)
    downloaded = client.get(base + "/download", headers=auth_headers(admin))
    assert downloaded.status_code == 200
    result = tmp_path / "downloaded.mkv"
    result.write_bytes(downloaded.content)
    frames = _media("ffmpeg", "-v", "error", "-xerror", "-i", str(result), "-map", "0:v:0",
                    "-fps_mode", "passthrough", "-pix_fmt", "rgb24", "-threads", "1", "-f", "rawvideo", "-")
    frame_size = 64 * 64 * 3
    assert len(frames) == 60 * frame_size
    for index in range(60):
        center = index * frame_size + (32 * 64 + 32) * 3
        red, green, blue = frames[center:center + 3]
        assert (red < 30 and green < 30 and blue > 210) if index < 30 else (red > 210 and green > 210 and blue < 30)
    assert all(path.read_bytes() == data for path, data in originals.items())


@pytest.mark.parametrize("original_metadata", ["retained", "purged", "legacy_receipt"])
def test_ready_export_can_make_first_manifest_after_source_removal(client, api_db, original_metadata):
    db, _ = api_db
    admin, camera = add_user(db), add_camera(db)
    segment = add_media_segment(db, camera, seconds=3)
    segment.checksum = "a" * 64
    db.commit()
    source_id = segment.id
    source = Path(settings.storage_root) / segment.relative_path
    job = create_done_export(client, db, admin, camera, segment)
    output = Path(settings.storage_exports) / job.internal_output_path
    output_bytes = output.read_bytes()
    assert job.internal_manifest_path is None
    if original_metadata == "legacy_receipt":
        receipt_path = output.with_suffix(".render.json")
        old_version = json.loads(receipt_path.read_bytes())
        old_version["version"] = 2
        old_version.pop("source_segments", None)
        receipt_path.write_text(json.dumps(old_version), encoding="utf-8")

    decision = recording_retention.execute_segments(
        db, [segment], actor=admin, operation="manual_single_delete", reason="test cleanup of the original",
        policy=recording_retention.EXECUTION_POLICY_MANUAL_COMPLETE,
    )
    db.expire_all()
    assert decision["deleted_count"] == 1 and not source.exists()
    metadata = db.get(RecordingSegment, source_id)
    assert metadata.status == "deleted"
    if original_metadata == "purged":
        db.delete(metadata)
        db.commit()
    assert output.read_bytes() == output_bytes

    base = f"/archive/exports/{job.id}"
    headers = auth_headers(admin)
    passport = client.post(base + "/manifest", headers=headers)
    assert passport.status_code == 200, passport.text
    public_source = passport.json()["source"]
    assert public_source["source_segment_ids"] == [source_id]
    assert public_source["segments"][0]["checksum"] == "a" * 64
    token = client.post(base + "/download-token", headers=headers)
    assert token.status_code == 200, token.text
    reply = client.get(base + "/file", params={"media_token": token.json()["media_token"]},
                       headers={"Range": "bytes=1-511"})
    assert reply.status_code == 206
    assert reply.headers["content-range"] == f"bytes 1-511/{len(output_bytes)}"
    assert reply.content == output_bytes[1:512]


@pytest.mark.parametrize("mode", ["copy", "encode"])
def test_concurrent_exports_on_same_volume_cannot_spend_same_bytes(setup, monkeypatch, mode):
    ctx = setup
    camera = assign(ctx, source="source")
    camera_id, actor_id, actor_type = camera.id, ctx.owner.id, type(ctx.owner)
    start = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0) - timedelta(minutes=10)
    segment, source = add_root_segment(ctx, camera, root_name="source", name="shared-budget.mkv")
    _media("ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=25:d=12",
           "-c:v", "mpeg4", "-q:v", "3", "-bf", "0", "-threads", "1", "-y", str(source))
    segment.started_at, segment.ended_at = start, start + timedelta(seconds=12)
    segment.duration_sec, segment.size_bytes = 12, source.stat().st_size
    ctx.db.commit()
    original = source.read_bytes()
    trim = timedelta(seconds=.2 if mode == "encode" else 0)

    def create():
        return exports.create_archive_export_job(
            ctx.db, actor=ctx.db.get(actor_type, actor_id), camera_id=camera_id,
            start_ts=(start + trim).replace(tzinfo=timezone.utc),
            end_ts=(start + timedelta(seconds=12) - trim).replace(tzinfo=timezone.utc),
        ).id

    def render(identifier, start_together=None):
        with ctx.Session() as db:
            actor = db.get(actor_type, actor_id)
            if start_together is not None:
                start_together.wait()
            job = exports.generate_archive_export_job(db, export_id=identifier, actor=actor)
            return job.status, job.error_code

    reference = create()
    assert render(reference) == ("done", None)
    ctx.db.expire_all()
    root = Path(settings.storage_exports)
    ref = root / ctx.db.get(ArchiveExportJob, reference).internal_output_path
    reserve = exports.EXPORT_FREE_SPACE_RESERVE_BYTES
    per_clip = max(ref.stat().st_size, source.stat().st_size) if mode == "copy" else ref.stat().st_size
    overhead = exports.EXPORT_MUX_HEADROOM_BYTES
    assert per_clip > overhead + 4096
    free_initial = reserve + overhead + per_clip + 4096
    identifiers = [create(), create()]
    start_together = Barrier(2, timeout=10)
    first_can_write = Event()
    mutex = Lock()
    live_writers = 0
    max_writers = 0
    write_count = 0
    observations = []
    actual_tool = exports._run_media_tool

    def free_space(_path):
        used = 0
        for path in root.rglob("*.mkv"):
            if path != ref:
                try:
                    used += path.stat().st_size
                except FileNotFoundError:
                    pass  # atomic publication may move a file being measured
        return SimpleNamespace(free=free_initial - used)

    def measured_write(args, **kwargs):
        if args[0] != "ffmpeg":
            return actual_tool(args, **kwargs)
        nonlocal live_writers, max_writers, write_count
        with mutex:
            live_writers += 1
            write_count += 1
            max_writers = max(max_writers, live_writers)
            first = write_count == 1
            if live_writers > 1:
                first_can_write.set()
        try:
            if first:
                # A second simultaneous writer can enter in the broken version.
                # In the fixed version it waits for the first job to publish.
                first_can_write.wait(1.5)
            result = actual_tool(args, **kwargs)
            with mutex:
                observations.append(free_space(root).free)
            return result
        finally:
            with mutex:
                live_writers -= 1

    monkeypatch.setattr(exports.shutil, "disk_usage", free_space)
    monkeypatch.setattr(exports, "_run_media_tool", measured_write)
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(lambda identifier: render(identifier, start_together), identifiers))
    assert max_writers == 1 and min(observations) >= reserve, (max_writers, observations, results)
    assert results.count(("done", None)) == 1 and results.count(("failed", "insufficient_export_space")) == 1, results
    assert source.read_bytes() == original
