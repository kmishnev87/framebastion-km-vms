from datetime import datetime, timedelta
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.services import recording_storage as store


def test_reuse_root_discovery_without_caching_file_truth(tmp_path, monkeypatch):
    mount = tmp_path / "test-archive"
    namespace = mount / store.KMVMS_RECORDINGS_NAMESPACE
    namespace.mkdir(parents=True)
    first = namespace / "first.mkv"
    first.write_bytes(b"fixture")
    foreign = tmp_path / "not-in-archive.mkv"
    foreign.write_bytes(b"unrelated fixture")
    (namespace / "symlink.mkv").symlink_to(foreign)
    records = []
    clock = datetime(2026, 11, 24, 10)
    for index, filename in enumerate(("first.mkv", "missing.mkv", "symlink.mkv") * 85):
        records.append(SimpleNamespace(archive_root_id="test-archive", archive_root_resolution_status="resolved",
            relative_path=str(Path(store.KMVMS_RECORDINGS_NAMESPACE) / filename),
            started_at=clock + timedelta(seconds=index)))

    counts = {"manifest": 0, "root_status": 0, "lookup": 0}
    original_status = store.root_status

    def manifest():
        counts["manifest"] += 1
        return {"test-archive": {"backend_runtime_path": str(mount)}}

    def status(path):
        counts["root_status"] += 1
        return original_status(path)

    class Db:
        def get(self, _model, key):
            assert key == "test-archive"
            counts["lookup"] += 1
            return SimpleNamespace(id=key, root_path=str(mount), is_active=False)

    monkeypatch.setattr(settings, "storage_root", str(tmp_path / "not-default"))
    monkeypatch.setattr(store, "_archive_roots_runtime_entries", manifest)
    monkeypatch.setattr(store, "root_status", status)
    snapshot = store.ArchiveReadSnapshot(Db())
    for i, row in enumerate(records):
        root, access = snapshot.root_state(row)
        assert access["read_access_state"] == "available"
        if i % 3 == 0:
            assert snapshot.file_path(row, root) == first
        else:
            with pytest.raises((FileNotFoundError, ValueError)):
                snapshot.file_path(row, root)
    assert counts == {"manifest": 1, "root_status": 1, "lookup": 1}

    first.unlink()
    with pytest.raises(FileNotFoundError):
        snapshot.file_path(records[0], root)
    assert store.ArchiveReadSnapshot(Db()).root_state(records[0])[0] == root
    assert counts == {"manifest": 2, "root_status": 2, "lookup": 2}


@pytest.mark.skipif(os.open not in os.supports_dir_fd or os.stat not in os.supports_dir_fd,
                    reason="directory-relative reads unavailable")
def test_range_snapshot_reuses_pinned_directory_but_checks_every_leaf(tmp_path, monkeypatch):
    folder = tmp_path / "job" / "day"
    folder.mkdir(parents=True)
    paths = [folder / f"{index}.mkv" for index in range(30)]
    for path in paths:
        path.touch()
    separate = tmp_path.parent / f"foreign-{tmp_path.name}.mkv"
    separate.touch()
    (folder / "escape").symlink_to(separate)
    row = SimpleNamespace()

    real_open = os.open
    opened = []
    def counted(name, *args, **kwargs):
        fd = real_open(name, *args, **kwargs)
        opened.append(fd)
        return fd

    with store.ArchiveReadSnapshot(None, group_files=True) as snapshot:
        monkeypatch.setattr(os, "open", counted)
        for path in paths:
            row.relative_path = path.relative_to(tmp_path).as_posix()
            assert snapshot.file_path(row, tmp_path) == path
        assert len(opened) == 3  # root, job and day only, not 30 path traversals
        paths[-1].unlink()
        with pytest.raises(FileNotFoundError):
            snapshot.file_path(row, tmp_path)
        row.relative_path = "job/day/escape"
        with pytest.raises(ValueError, match="path_outside_archive_root"):
            snapshot.file_path(row, tmp_path)
        pinned = next(iter(snapshot._parents.values()))
    with pytest.raises(OSError):
        os.fstat(pinned)
