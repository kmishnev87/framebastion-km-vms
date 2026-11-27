"""Archive artifact identity, range read, and whole-source rendering contracts."""

import asyncio
import hashlib
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.models.recording import ArchiveExportJob
from app.routers.archive_exports import _VerifiedArchiveFileResponse
from app.services import archive_exports as exports
from test_archive_export_regressions import _generate, _media, _submit
from test_archive_export_stage11 import (
    add_camera, add_media_segment, add_segment, add_user, api_db, auth_headers, client, create_done_export,
    require_ffmpeg,
)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux inode change-time contract")
@pytest.mark.parametrize("update", ["overwrite", "replace"])
def test_validated_download_ranges_and_passport_reuse_only_unchanged_linux_inode(client, api_db, monkeypatch, update):
    db, _ = api_db
    actor, camera = add_user(db), add_camera(db)
    job = create_done_export(client, db, actor, camera, add_media_segment(db, camera, seconds=3))
    path = Path(settings.storage_exports) / job.internal_output_path
    original = path.read_bytes()
    info = path.stat()
    headers = auth_headers(actor)
    base = f"/archive/exports/{job.id}"
    hashed = []
    hash_handle = exports._sha256_handle

    def counting_hash(handle):
        hashed.append(os.fstat(handle.fileno()).st_size)
        return hash_handle(handle)

    # Advance the cache's wall-clock check without sleeping or turning off
    # verification of the real inode facts.
    clock = exports.time.time_ns
    monkeypatch.setattr(exports, "time", SimpleNamespace(time_ns=lambda: clock() + 3_000_000_000))
    monkeypatch.setattr(exports, "_sha256_handle", counting_hash)
    passport = client.post(base + "/manifest", headers=headers)
    assert passport.status_code == 200, passport.text
    assert passport.json()["output"]["sha256"] == hashlib.sha256(original).hexdigest()
    token = client.post(base + "/download-token", headers=headers)
    assert token.status_code == 200, token.text
    args = {"media_token": token.json()["media_token"]}
    for start, end in ((1, 127), (200, 399)):
        reply = client.get(base + "/file", params=args, headers={"Range": f"bytes={start}-{end}"})
        assert reply.status_code == 206
        assert reply.headers["content-range"] == f"bytes {start}-{end}/{len(original)}"
        assert reply.headers["etag"] == f'"{job.internal_checksum}"'
        assert reply.content == original[start:end + 1]
    reply = client.get(base + "/file", params=args, headers={
        "Range": "bytes=200-399", "If-Range": '"other"',
    })
    assert reply.status_code == 200 and reply.content == original
    multi = client.get(base + "/file", params=args, headers={"Range": "bytes=0-4,20-28"})
    assert multi.status_code == 206
    assert multi.headers["content-type"].startswith("multipart/byteranges; boundary=")
    assert str(len(multi.content)) == multi.headers["content-length"]
    assert f"Content-Range: bytes 0-4/{len(original)}\r\n\r\n".encode() + original[:5] in multi.content
    assert f"Content-Range: bytes 20-28/{len(original)}\r\n\r\n".encode() + original[20:29] in multi.content
    assert client.get(base + "/manifest/download", headers=headers).status_code == 200
    assert hashed == [len(original)]

    modified = original[:-1] + bytes([original[-1] ^ 1])
    changed = path if update == "overwrite" else path.with_suffix(".other")
    changed.write_bytes(modified)
    os.utime(changed, ns=(info.st_atime_ns, info.st_mtime_ns))
    if update == "replace":
        changed.replace(path)
    assert path.stat().st_size == info.st_size and path.stat().st_mtime_ns == info.st_mtime_ns
    assert exports._file_version(path.stat()) != exports._file_version(info)
    rejected_range = client.get(base + "/file", params=args, headers={"Range": "bytes=1-127"})
    assert rejected_range.status_code == 409 and rejected_range.json()["detail"] == "checksum_mismatch"
    rejected_passport = client.get(base + "/manifest/download", headers=headers)
    assert rejected_passport.status_code == 409 and rejected_passport.json()["detail"] == "checksum_mismatch"
    assert len(hashed) == 3  # Never cache an artifact that failed expected SHA-256.


@pytest.mark.skipif(sys.platform != "linux", reason="Linux inode change-time contract")
@pytest.mark.parametrize("fresh_local", [True, False])
def test_fresh_clip_passport_and_resume_keep_the_timestamp_safety_budget(client, api_db, monkeypatch, fresh_local):
    db, _ = api_db
    actor, camera = add_user(db), add_camera(db)
    job = create_done_export(client, db, actor, camera, add_media_segment(db, camera, seconds=3))
    path = Path(settings.storage_exports) / job.internal_output_path
    source = path.read_bytes()
    stamp = path.stat()
    clock = [stamp.st_ctime_ns + 1]
    naps = []
    reads = []
    run_hash = exports._sha256_handle

    def sleep(seconds):
        naps.append(seconds)
        clock[0] += round(seconds * 1_000_000_000)

    def count(handle):
        reads.append(os.fstat(handle.fileno()).st_size)
        return run_hash(handle)

    monkeypatch.setattr(exports, "time", SimpleNamespace(time_ns=lambda: clock[0], sleep=sleep))
    monkeypatch.setattr(exports, "_local_checksum_clock", lambda _fd: fresh_local)
    monkeypatch.setattr(exports, "_sha256_handle", count)
    endpoint = f"/archive/exports/{job.id}"
    headers = auth_headers(actor)
    assert client.post(endpoint + "/manifest", headers=headers).status_code == 200
    token = client.post(endpoint + "/download-token", headers=headers)
    assert token.status_code == 200
    params = {"media_token": token.json()["media_token"]}
    for start in (0, 40):
        result = client.get(endpoint + "/file", params=params, headers={"Range": f"bytes={start}-{start + 9}"})
        assert result.status_code == 206 and result.content == source[start:start + 10]
    assert reads == [len(source)] * (1 if fresh_local else 3)
    assert (len(naps) == 1 and 0 < naps[0] <= .05) if fresh_local else not naps

    clock[0] = stamp.st_ctime_ns + 3_000_000_000
    assert client.get(endpoint + "/manifest/download", headers=headers).status_code == 200
    assert client.get(endpoint + "/file", params=params, headers={"Range": "bytes=0-9"}).status_code == 206
    assert len(reads) == (1 if fresh_local else 4)


def test_verified_response_closes_on_disconnect_even_if_server_send_does_not_raise(tmp_path):
    path = tmp_path / "download.mkv"
    payload = b"abc" * (_VerifiedArchiveFileResponse.chunk_size // 3 + 2)
    path.write_bytes(payload)
    handle = path.open("rb")
    verified = exports.VerifiedArchiveOutput(path, handle, os.fstat(handle.fileno()), hashlib.sha256(payload).hexdigest())
    response = _VerifiedArchiveFileResponse(verified, filename="download.mkv", media_type="video/x-matroska")

    async def exercise():
        sent = []
        first_chunk = asyncio.Event()

        async def receive():
            await first_chunk.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)
            if message["type"] == "http.response.body":
                first_chunk.set()
                await asyncio.Future()  # A disconnected sink does not complete the write.

        await asyncio.wait_for(response(
            {"type": "http", "method": "GET", "headers": [], "extensions": {"http.response.pathsend": {}}},
            receive, send,
        ), timeout=2)
        assert [message["type"] for message in sent] == ["http.response.start", "http.response.body"]
        assert sent[1]["more_body"] and sent[1]["body"] == payload[:response.chunk_size]

    asyncio.run(exercise())
    assert handle.closed


def test_large_verified_transfers_use_bounded_blocks_without_range_or_head_regressions(tmp_path):
    path = tmp_path / "parallel.mkv"
    size = 96 * 1024**2 + 7
    with path.open("wb") as writer:
        writer.truncate(size)
        writer.seek(size - 58)
        writer.write(b"fixture near the end")

    async def exercise():
        async def transfer(method, header_range, block):
            handle = path.open("rb")
            verified = exports.VerifiedArchiveOutput(path, handle, os.fstat(handle.fileno()), "test-fixture")
            response = _VerifiedArchiveFileResponse(verified, filename="parallel.mkv", media_type="video/x-matroska")
            if block is not None:
                response.chunk_size = block
            result = {"count": 0, "bytes": 0, "max_block": 0, "hash": hashlib.sha256()}

            async def receive():
                await asyncio.Future()

            async def send(message):
                if message["type"] == "http.response.start":
                    result["status"] = message["status"]
                    result["headers"] = dict(message["headers"])
                else:
                    data = message["body"]
                    if data:
                        result["count"] += 1
                        result["bytes"] += len(data)
                        result["max_block"] = max(result["max_block"], len(data))
                        result["hash"].update(data)

            headers = [(b"range", header_range)] if header_range else []
            await response({"type": "http", "method": method, "headers": headers, "extensions": {}}, receive, send)
            assert handle.closed
            result["hash"] = result["hash"].hexdigest()
            return result

        variants = []
        for chunk_size in (64 * 1024, 256 * 1024, None, 1024 * 1024):
            # Simulate two concurrent readers at each size, one of which
            # resumes in the middle of a block and reads up to EOF.
            full, resumed, head = await asyncio.gather(
                transfer("GET", None, chunk_size), transfer("GET", b"bytes=200003-", chunk_size),
                transfer("HEAD", b"bytes=12-42", chunk_size),
            )
            assert full["status"] == 200 and full["bytes"] == size
            assert resumed["status"] == 206 and resumed["bytes"] == size - 200003
            assert resumed["headers"][b"content-range"] == f"bytes 200003-{size - 1}/{size}".encode()
            assert head["status"] == 206 and head["count"] == 0 and head["headers"][b"content-length"] == b"31"
            variants.append((full, resumed))
        assert [full["count"] for full, _ in variants] == [1537, 385, 193, 97]
        assert variants[2][0]["max_block"] == 512 * 1024
        assert all((full["hash"], resume["hash"]) == (variants[0][0]["hash"], variants[0][1]["hash"])
                   for full, resume in variants)

    asyncio.run(exercise())


def _clock_and_content(path, track):
    # A decoded frame checksum includes its presentation time, duration and
    # order. Both camera cuts and AAC seams must match the existing remux.
    result = _media("ffmpeg", "-v", "error", "-xerror", "-i", str(path), "-map", track,
                    "-fps_mode", "passthrough", "-threads", "1", "-f", "framemd5", "-")
    return [line for line in result.splitlines() if not line.startswith(b"#")]


def test_direct_concat_rejects_nominal_duration_without_the_corresponding_tail():
    video = {"index": 0, "start_pts": 0, "codec_name": "h264", "time_base": "1/1000"}
    data = {
        "format": {"format_name": "matroska,webm", "start_time": "0", "duration": "3.000"},
        "streams": [video],
        "packets": [
            {"stream_index": 0, "pts_time": "0", "duration_time": "0.040", "flags": "K__"},
            {"stream_index": 0, "pts_time": "2.960", "duration_time": "0.040", "flags": "___"},
        ],
    }
    assert exports._direct_concat_input(Path("segment.mkv"), data, video, None)
    data["packets"][-1]["pts_time"] = "2.800"
    assert not exports._direct_concat_input(Path("segment.mkv"), data, video, None)


@pytest.mark.parametrize("with_audio", [False, True])
def test_compatible_trimmed_chain_uses_one_render_and_keeps_cut_boundaries(client, api_db, monkeypatch, tmp_path, with_audio):
    require_ffmpeg()
    db, _ = api_db
    actor, camera = add_user(db), add_camera(db)
    start = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0) - timedelta(minutes=10)
    cursor = start
    for index, (color, pitch) in enumerate((("blue", 315), ("yellow", 420), ("green", 570))):
        name = f"trim-{index}.mkv"
        target = Path(settings.storage_root) / "kmvms/recordings" / camera.storage_folder_name / name
        target.parent.mkdir(parents=True, exist_ok=True)
        audio = []
        if with_audio:
            tone = tmp_path / f"trim-sound-{index}.aac"
            _media("ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"sine=frequency={pitch}:sample_rate=48000:duration=3",
                   "-c:a", "aac", "-f", "adts", "-y", str(tone))
            audio = ["-i", str(tone), "-c:a", "copy"]
        video = f"color={color}:s=64x64:r=25:d=3"
        if index == 0:
            video = ("color=red:s=64x64:r=25:d=0.80[p];color=blue:s=64x64:r=25:d=2.20[q];"
                     "[p][q]concat=n=2:v=1:a=0")
        elif index == 2:
            video = ("color=green:s=64x64:r=25:d=2.12[p];color=red:s=64x64:r=25:d=0.88[q];"
                     "[p][q]concat=n=2:v=1:a=0")
        _media("ffmpeg", "-v", "error", "-f", "lavfi", "-i", video, *audio, "-c:v", "libx264",
               "-threads", "1", "-bf", "2", "-g", "100", "-sc_threshold", "0", "-y", str(target))
        duration = exports._ffprobe_duration(target)
        assert duration is not None
        segment = add_segment(db, camera, started=cursor, seconds=3, write_file=False,
                              name=name, size=target.stat().st_size)
        cursor += timedelta(seconds=duration)
        segment.ended_at = cursor
        segment.container_format = "mkv"
        db.commit()

    left, right = start + timedelta(seconds=.84), cursor - timedelta(seconds=.96)
    run_media = exports._run_media_tool
    def render():
        identifier = _submit(client, actor, camera, left, right)
        job = _generate(client, actor, identifier)
        assert job["status"] == "done", job
        db.expire_all()
        return Path(settings.storage_exports) / db.get(ArchiveExportJob, identifier).internal_output_path

    outputs = []
    media_results = []
    def note_render(args, **kwargs):
        result = run_media(args, **kwargs)
        if args[0] == "ffmpeg" and kwargs.get("output_file"):
            outputs.append(Path(args[-1]).name)
            media_results.append((args, result.returncode, result.stderr))
        return result
    monkeypatch.setattr(exports, "_run_media_tool", note_render)
    fast = render()
    assert outputs == ["result.mkv"], media_results
    monkeypatch.setattr(exports, "_try_render_edge_cut", lambda *_: None)
    outputs.clear()
    original = render()
    assert outputs == ["part_000.mkv", "part_001.mkv", "part_002.mkv", "result.mkv"]

    def colors(path):
        raw = _media("ffmpeg", "-v", "error", "-xerror", "-i", str(path), "-map", "0:v:0",
                     "-fps_mode", "passthrough", "-threads", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-")
        assert len(raw) % (64 * 64 * 3) == 0
        return [tuple(component > 100 for component in raw[offset:offset + 3])
                for offset in range(0, len(raw), 64 * 64 * 3)]

    expected = colors(original)
    actual = colors(fast)
    assert list(dict.fromkeys(actual)) == [(False, False, True), (True, True, False), (False, True, False)]
    if not with_audio:
        assert actual == expected
    else:
        # Continuous AAC has one start/encoder delay instead of one per part.
        # At the old seams there can be a one-frame rounding difference.
        assert all(abs(actual.count(color) - expected.count(color)) <= 1 for color in set(expected))
        audio_frames = _clock_and_content(fast, "0:a:0")
        assert audio_frames
    assert abs(exports._ffprobe_duration(fast) - (right - left).total_seconds()) < .1


@pytest.mark.parametrize("with_audio", [False, True])
def test_whole_matroska_direct_concat_keeps_decoded_timing_and_skips_parts(client, api_db, monkeypatch, tmp_path, with_audio):
    require_ffmpeg()
    db, _ = api_db
    actor, camera = add_user(db), add_camera(db)
    start = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0) - timedelta(minutes=10)
    cursor = start
    for index, (color, pitch) in enumerate((("blue", 315), ("yellow", 420))):
        name = f"direct-{index}.mkv"
        target = Path(settings.storage_root) / "kmvms/recordings" / camera.storage_folder_name / name
        target.parent.mkdir(parents=True, exist_ok=True)
        audio = []
        if with_audio:
            # Remux AAC packets as a camera RTSP recorder would, without the
            # encoder priming/edit metadata intentionally excluded by the fast path.
            tone = tmp_path / f"sound-{index}.aac"
            _media("ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"sine=frequency={pitch}:sample_rate=48000:duration=3",
                   "-c:a", "aac", "-f", "adts", "-y", str(tone))
            audio = ["-i", str(tone), "-c:a", "copy"]
        _media("ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color={color}:s=64x64:r=25:d=3",
               *audio, "-c:v", "libx264", "-threads", "1", "-bf", "2", "-y", str(target))
        duration = exports._ffprobe_duration(target)
        assert duration is not None
        segment = add_segment(db, camera, started=cursor, seconds=3, write_file=False,
                              name=name, size=target.stat().st_size)
        cursor += timedelta(seconds=duration)
        segment.ended_at = cursor
        segment.container_format = "mkv"
        db.commit()

    def render():
        identifier = _submit(client, actor, camera, start, cursor)
        job = _generate(client, actor, identifier)
        assert job["status"] == "done", job
        db.expire_all()
        file = Path(settings.storage_exports) / db.get(ArchiveExportJob, identifier).internal_output_path
        receipt = json.loads(file.with_suffix(".render.json").read_bytes())
        assert receipt["mode"] == "copy"
        return file, receipt

    original_trim = exports._trim_segment
    monkeypatch.setattr(exports, "_trim_segment", lambda **_: pytest.fail("whole-source fast path wrote a scratch part"))
    fast, fast_meta = render()
    monkeypatch.setattr(exports, "_trim_segment", original_trim)
    monkeypatch.setattr(exports, "_direct_concat_input", lambda *_: False)
    baseline, baseline_meta = render()
    assert fast_meta["duration"] == baseline_meta["duration"]
    video = _clock_and_content(fast, "0:v:0")
    assert len(video) == 150
    assert video == _clock_and_content(baseline, "0:v:0")
    if with_audio:
        assert _clock_and_content(fast, "0:a:0") == _clock_and_content(baseline, "0:a:0")
