import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock
import pytest

from test_self_recovery_stage1374 import worker


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="inotify is Linux-only")
def test_long_running_writer_discovers_only_changed_names(worker, monkeypatch, tmp_path):
    directory = tmp_path / "segments"
    directory.mkdir()
    job = worker.RecordingJob(1, "Camera", "camera", "always", True)
    job.archive_root_path = tmp_path
    job.current_output_path = str(directory / "Camera-%Y-%m-%dT%H-%M-%S%z.mkv")
    began = datetime(2026, 11, 1)
    paths = []
    for n in range(720):
        path = directory / f"Camera-{began + timedelta(minutes=n * 5):%Y-%m-%dT%H-%M-%S}+0000.mkv"
        path.touch()
        paths.append(path)
    job.processed_segment_names.update(path.name for path in paths[:-1])
    assert worker.discover_job_segments(job) == paths[-1:]
    watch = job.segment_directory_watch
    assert watch is not None
    job.known_segment_paths.add(f"segments/{paths[-1].name}")
    original = Path.iterdir
    scanned = []

    def enumerate_directory(path):
        if path == directory:
            scanned.append(path)
        return original(path)

    monkeypatch.setattr(Path, "iterdir", enumerate_directory)
    job.segment_directory_checked_at = time.monotonic() - 65
    assert worker.discover_job_segments(job) == paths[-1:] and not scanned
    new_file = directory / f"Camera-{began + timedelta(minutes=720 * 5):%Y-%m-%dT%H-%M-%S}+0000.mkv"
    temporary = directory / "unpublished.tmp"
    temporary.touch()
    temporary.rename(new_file)
    paths[0].unlink()
    assert worker.discover_job_segments(job) == [paths[-1], new_file]
    assert not scanned and paths[0].name not in job.processed_segment_names
    paths[-1].unlink()
    assert worker.discover_job_segments(job) == [new_file]
    assert not job.known_segment_paths and not scanned

    # An unreadable or overflowing stream must not leave stale metadata.
    lucky_recovery = directory / "Camera-2026-11-05T00-00-00+0000.mkv"
    lucky_recovery.touch()
    monkeypatch.setattr(watch, "changes", lambda: None)
    assert worker.discover_job_segments(job) == [new_file, lucky_recovery]
    assert scanned == [directory] and watch.fd == -1
    current_watch = job.segment_directory_watch
    worker.reset_segment_directory_watch(job)
    assert current_watch.fd == -1 and job.segment_directory_watch is None


def test_no_notification_backend_keeps_signature_and_timer_fallback(worker, monkeypatch, tmp_path):
    job = worker.RecordingJob(1, "Camera", "camera", "always", True)
    job.archive_root_path = tmp_path
    job.current_output_path = str(tmp_path / "Camera-%Y-%m-%dT%H-%M-%S%z.mkv")
    monkeypatch.setattr(worker.SegmentDirectoryWatch, "open", lambda _: None)
    first = tmp_path / "Camera-2026-11-01T00-00-00+0000.mkv"
    first.touch()
    assert worker.discover_job_segments(job) == [first]
    second = tmp_path / "Camera-2026-11-01T00-05-00+0000.mkv"
    second.touch()
    assert worker.discover_job_segments(job) == [first, second]
    second.unlink()
    job.segment_directory_checked_at = time.monotonic() - 61
    # Pretend the network filesystem returned the already-updated signature.
    stat = tmp_path.stat()
    job.segment_directory_signature = (
        str(tmp_path), job.current_output_path, stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size,
    )
    assert worker.discover_job_segments(job) == [first]


def test_finished_files_are_not_refinalized_and_retention_releases_names(worker, monkeypatch, tmp_path):
    job = worker.RecordingJob(1, "Camera", "camera", "always", True)
    job.db_job_id = "stage14"
    job.archive_root_path = tmp_path
    directory = tmp_path / "segments"
    directory.mkdir()
    job.current_output_path = str(directory / "Camera-%Y-%m-%dT%H-%M-%S%z.mkv")
    for minute in range(5):
        (directory / f"Camera-2026-11-04T12-{minute:02}-00+0000.mkv").write_bytes(b"frame")
    created = Mock(side_effect=lambda job, path: job.known_segment_paths.add(worker.storage_relative_path(path, root=tmp_path)))
    finalized = Mock(side_effect=lambda job, path: worker.remember_processed_segment(job, path))
    monkeypatch.setattr(worker, "create_segment_metadata_if_needed", created)
    monkeypatch.setattr(worker, "finalize_segment_path", finalized)
    monkeypatch.setattr(worker, "update_writing_segment_progress", Mock())
    worker.sync_segment_metadata_for_job(job)
    assert finalized.call_count == 4
    for _ in range(20):
        worker.sync_segment_metadata_for_job(job)
    assert finalized.call_count == 4
    assert len(job.segment_discovery_cache) == 1
    assert len(job.known_segment_paths) == 1
    (directory / "Camera-2026-11-04T12-05-00+0000.mkv").write_bytes(b"frame")
    worker.sync_segment_metadata_for_job(job)
    assert finalized.call_count == 5
    (directory / "Camera-2026-11-04T12-00-00+0000.mkv").unlink()
    worker.sync_segment_metadata_for_job(job)
    assert "Camera-2026-11-04T12-00-00+0000.mkv" not in job.processed_segment_names


def test_metadata_work_per_poll_is_bounded_but_latest_file_is_included(worker, monkeypatch, tmp_path):
    job = worker.RecordingJob(1, "Camera", "camera", "always", True)
    job.db_job_id = "stage14"
    job.archive_root_path = tmp_path
    job.current_output_path = str(tmp_path / "Camera-%Y-%m-%dT%H-%M-%S%z.mkv")
    for second in range(200):
        (tmp_path / f"Camera-2026-11-04T12-{second // 60:02}-{second % 60:02}+0000.mkv").write_bytes(b"frame")
    created = Mock()
    progress = Mock()
    monkeypatch.setattr(worker, "create_segment_metadata_if_needed", created)
    monkeypatch.setattr(worker, "finalize_segment_path", Mock())
    monkeypatch.setattr(worker, "update_writing_segment_progress", progress)
    worker.sync_segment_metadata_for_job(job)
    assert created.call_count == worker.SEGMENT_METADATA_BATCH_SIZE
    assert progress.call_args.args[1].name == "Camera-2026-11-04T12-03-19+0000.mkv"


@pytest.mark.parametrize("renamed", ["New-Name", "Camera__deleted_1_123"])
def test_writer_keeps_original_prefix_after_rename_and_discovery_refresh(worker, monkeypatch, tmp_path, renamed):
    job = worker.RecordingJob(1, "Original", "camera", "always", True)
    job.db_job_id = "original-writer"
    job.archive_root_path = tmp_path
    job.current_output_path = str(tmp_path / "Original-%Y-%m-%dT%H-%M-%S%z.mkv")
    original = tmp_path / "Original-2026-11-05T12-00-00+0000.mkv"
    original.write_bytes(b"original-tail")
    foreign = tmp_path / "Other-2026-11-05T12-00-00+0000.mkv"
    foreign.write_bytes(b"foreign")
    assert worker.discover_job_segments(job) == [original]
    job.camera_name = renamed
    job.segment_directory_checked_at = 0
    assert worker.discover_job_segments(job) == [original]
    rotated = tmp_path / "Original-2026-11-05T12-05-00+0000.mkv"
    rotated.write_bytes(b"rotated-tail")
    assert worker.discover_job_segments(job) == [original, rotated]
    finalized = []
    monkeypatch.setattr(worker, "create_segment_metadata_if_needed", Mock())
    monkeypatch.setattr(worker, "update_writing_segment_progress", Mock())
    def finish(job, path):
        finalized.append(path)
        worker.remember_processed_segment(job, path)
    monkeypatch.setattr(worker, "finalize_segment_path", finish)
    worker.sync_segment_metadata_for_job(job)
    assert finalized == [original]
    worker.sync_segment_metadata_for_job(job)
    assert finalized == [original]
    assert original.read_bytes() == b"original-tail" and foreign.read_bytes() == b"foreign"
    new_file = tmp_path / f"{worker.safe_name(renamed)}-2026-11-05T12-10-00+0000.mkv"
    new_file.write_bytes(b"new-writer")
    job.current_output_path = str(tmp_path / f"{worker.safe_name(renamed)}-%Y-%m-%dT%H-%M-%S%z.mkv")
    assert worker.discover_job_segments(job) == [new_file]
