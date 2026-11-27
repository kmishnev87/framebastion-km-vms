"""Real media, not a mock launch: scoped reads, writes and HLS rotation."""
import os
import shutil
import subprocess
import sys

import pytest

from app.services.media_process import landlock_available, media_process


pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or not shutil.which("ffmpeg") or not shutil.which("setpriv"),
    reason="requires the Linux media test image",
)


def launch(args, **scope):
    command, options = media_process(args, **scope)
    return subprocess.run(command, **options, capture_output=True, timeout=15)


def test_media_children_receive_no_server_environment(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "fixture-not-a-real-secret")
    monkeypatch.setenv("DATABASE_URL", "fixture-not-a-real-connection")
    command, options = media_process(["/usr/bin/env"])
    if not landlock_available():
        assert "--no-new-privs" in command
    result = subprocess.run(command, **options, capture_output=True, check=True, timeout=10)
    assert b"JWT_SECRET" not in result.stdout and b"DATABASE_URL" not in result.stdout
    assert set(options["env"]) <= {"TZ", "PATH", "LANG"}
    if os.geteuid() == 0:
        proof = launch(["/usr/bin/id", "-u"])
        assert proof.returncode == 0 and proof.stdout.strip() == b"65534"


def test_ffmpeg_can_write_exact_export_and_rotate_private_hls(tmp_path):
    source = tmp_path / "source.mkv"
    sibling = tmp_path / "unrelated.mkv"
    source_args = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=96x64:r=10",
                   "-t", "5", "-c:v", "libx264", "-threads", "1", "-g", "5"]
    generated = launch([*source_args, "-y", str(source)], output_file=source)
    assert generated.returncode == 0, generated.stderr.decode(errors="replace")
    sibling.write_bytes(source.read_bytes())
    probe = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0"]
    approved = launch([*probe, str(source)], read_paths=(source,))
    assert approved.returncode == 0 and float(approved.stdout) >= 4.9
    if landlock_available():
        denied = launch([*probe, str(sibling)], read_paths=(source,))
        assert denied.returncode != 0
    live = tmp_path / "live"
    live.mkdir()
    result = launch(["ffmpeg", "-v", "error", "-i", str(source), "-c", "copy",
        "-f", "hls", "-hls_time", "0.5", "-hls_list_size", "2", "-hls_flags", "delete_segments+temp_file",
        "-hls_segment_filename", str(live / "chunk-%d.ts"), str(live / "index.m3u8")],
        read_paths=(source,), output_dir=live)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    playlist = (live / "index.m3u8").read_text(encoding="utf-8")
    assert "#EXT-X-MEDIA-SEQUENCE:8" in playlist
    assert not (live / "chunk-0.ts").exists()
    assert 2 <= len(list(live.glob("*.ts"))) <= 3
    assert sibling.read_bytes() == source.read_bytes()
