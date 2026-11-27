from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.utils.video_stream import stream_video


def test_opened_download_version_supports_a_verified_range(tmp_path):
    archive = tmp_path / "synthetic.mp4"
    archive.write_bytes(b"0123456789")
    app = FastAPI()

    @app.get("/fixture")
    def file_fixture(request: Request):
        return stream_video(request, archive, "video/mp4", filename=archive.name)

    with TestClient(app) as client:
        first = client.get("/fixture")
        assert first.status_code == 200
        etag = first.headers["ETag"]
        tail = client.get("/fixture", headers={"Range": "bytes=5-", "If-Range": etag})
        assert tail.status_code == 206
        assert tail.headers["Content-Range"] == "bytes 5-9/10"
        assert tail.headers["ETag"] == etag
        assert tail.content == b"56789"

        # A replacement of the same length cannot be appended to the old copy.
        replacement = tmp_path / "replacement.mp4"
        replacement.write_bytes(b"abcdefghij")
        replacement.replace(archive)
        new = client.get("/fixture", headers={"Range": "bytes=5-", "If-Range": etag})
        assert new.status_code == 200
        assert new.headers["ETag"] != etag
        assert new.content == b"abcdefghij"
