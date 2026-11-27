import os
from pathlib import Path
import subprocess
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "recorder"))
from recorder_core.media_process import landlock_available, media_command


def test_media_environment_does_not_inherit_service_credentials(monkeypatch):
    monkeypatch.setenv("KMVMS_TEST_PRIVATE_SETTING", "test-only-marker")
    monkeypatch.setenv("TZ", "Asia/Yekaterinburg")
    argv, env = media_command(["/usr/bin/env"])
    assert env["TZ"] == "Asia/Yekaterinburg"
    assert "DATABASE_URL" not in env and "KMVMS_TEST_PRIVATE_SETTING" not in env
    observed = subprocess.check_output(argv, env=env, timeout=6, text=True)
    assert "KMVMS_TEST_PRIVATE_SETTING" not in observed and "DATABASE_URL" not in observed


@pytest.mark.skipif(sys.platform != "linux", reason="Linux media worker")
def test_camera_receiver_drops_privileges():
    argv, env = media_command([sys.executable, "-c", "import os; print(os.geteuid(), os.getgroups())"])
    observed = subprocess.check_output(argv, env=env, timeout=6, text=True).strip()
    if os.geteuid() == 0:
        assert observed == "65534 []"
    else:
        assert observed.startswith(f"{os.geteuid()} ")


@pytest.mark.skipif(not landlock_available(), reason="requires Linux Landlock ABI 3")
def test_file_worker_cannot_open_archive_sibling(tmp_path):
    scope = tmp_path / "one-job"
    scope.mkdir()
    other = tmp_path / "different-camera.mkv"
    other.write_bytes(b"synthetic other camera")
    allowed = scope / "segment.mkv"
    script = """
from pathlib import Path
import sys
a, b = map(Path, sys.argv[1:])
a.write_bytes(b"my output")
try:
    b.read_bytes()
except PermissionError:
    pass
else:
    raise AssertionError("unrelated archive was readable")
try:
    b.write_bytes(b"incorrect write")
except PermissionError:
    pass
else:
    raise AssertionError("unrelated archive was writable")
"""
    argv, env = media_command([sys.executable, "-c", script, str(allowed), str(other)], output_dir=scope)
    subprocess.run(argv, env=env, timeout=6, check=True)
    assert allowed.read_bytes() == b"my output"
    assert other.read_bytes() == b"synthetic other camera"
