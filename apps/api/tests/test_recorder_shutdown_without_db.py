"""Shutdown still closes genuine writers before attempting database finalization."""
import subprocess
import time
from types import SimpleNamespace

from test_self_recovery_stage1374 import worker


def test_database_failure_does_not_leave_ffmpeg_running(worker, tmp_path, monkeypatch):
    failures = []
    buffers_closed = []

    def status(_job):
        raise RuntimeError("synthetic database unavailable")

    def finalize(job):
        failures.append(job.camera_id)
        raise RuntimeError("synthetic metadata cannot commit")

    monkeypatch.setattr(worker, "update_camera_status_from_job", status)
    monkeypatch.setattr(worker, "finalize_segments_for_job", finalize)
    procs = []
    try:
        for camera_id in (1, 2):
            filename = tmp_path / f"{camera_id}.mp4"
            proc = subprocess.Popen(
                ["ffmpeg", "-nostdin", "-v", "error", "-re", "-f", "lavfi", "-i", "testsrc2=s=160x96:r=12",
                 "-t", "20", "-c:v", "mpeg4", "-threads", "1", "-flush_packets", "1", str(filename)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            procs.append((proc, filename))
            job = worker.RecordingJob(camera_id, "fixture", "fixture", "always", True)
            job.process = proc
            job.event_buffer = SimpleNamespace(close=lambda key=camera_id: buffers_closed.append(key))
            worker.jobs[camera_id] = job
        deadline = time.monotonic() + 5
        while not all(path.exists() and path.stat().st_size > 44 for _, path in procs):
            assert time.monotonic() < deadline
            assert all(proc.poll() is None for proc, _ in procs)
            time.sleep(0.05)
        requested = worker.signal_shutdown_writers()
        assert requested == {1, 2}
        worker.finish_shutdown_writers(requested)
        assert failures == buffers_closed == [1, 2]
        assert all(job.process is None for job in worker.jobs.values())
        for proc, path in procs:
            assert proc.poll() is not None
            probe = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_type",
                 "-of", "default=noprint_wrappers=1", str(path)],
                capture_output=True, check=True, timeout=10,
            )
            assert b"codec_type=video" in probe.stdout
    finally:
        for proc, _ in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
