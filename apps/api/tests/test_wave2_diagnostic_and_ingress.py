import io
import zipfile
from types import SimpleNamespace

from app.core import request_client
from app.core.config import settings
from app.core.login_throttle import LoginThrottle
from app.routers import settings as diagnostics


def test_diagnostics_includes_bounded_service_logs_only(monkeypatch, tmp_path):
    previews = tmp_path / "previews"
    archive = tmp_path / "archive"
    archive.mkdir()
    (archive / "inventory.log").write_text("not a KM VMS service log", encoding="utf-8")
    expected = previews / "live" / "7" / "main" / "ffmpeg.log"
    expected.parent.mkdir(parents=True)
    expected.write_bytes(b"older diagnostic line\n" * 8000 + b"last diagnostic line\n")
    (previews / "other.log").write_text("unrelated", encoding="utf-8")
    monkeypatch.setattr(settings, "storage_previews", str(previews))
    monkeypatch.setattr(settings, "storage_root", str(archive))
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w") as bundle:
        diagnostics.write_file_logs(bundle, [{"camera_id": 7, "stream": "main"}] * 2)
    with zipfile.ZipFile(result) as bundle:
        assert bundle.namelist() == ["files/live/7/main/ffmpeg.log"]
        captured = bundle.read(bundle.namelist()[0])
        assert 0 < len(captured) <= diagnostics.DIAGNOSTIC_LOG_TAIL_BYTES
        assert captured.endswith(b"last diagnostic line\n")


def test_dedicated_proxy_keeps_legitimate_clients_separate(monkeypatch):
    monkeypatch.setattr(request_client, "_trusted_proxy_ips", lambda _peer: {"172.25.0.4"})
    monkeypatch.setattr(settings, "kmvms_tls_proxy_ips", "192.0.2.7")

    def from_proxy(client=None):
        headers = {"x-real-ip": "192.0.2.7", "x-kmvms-upstream-proto": "https"}
        if client:
            headers["x-kmvms-upstream-client"] = client
        return SimpleNamespace(headers=headers, client=SimpleNamespace(host="172.25.0.4"),
                               url=SimpleNamespace(scheme="http"))

    options = {"strict": True, "use_tls_proxy_client": True}
    a = request_client.request_client_ip(from_proxy("198.51.100.10"), **options)
    b = request_client.request_client_ip(from_proxy("2001:db8::15"), **options)
    assert (a, b) == ("198.51.100.10", "2001:db8::15")
    budget = LoginThrottle()
    budget.finish(budget.acquire(a))
    budget.finish(budget.acquire(b))
    assert budget.acquire(a).bucket is not budget.acquire(b).bucket
    assert request_client.request_client_ip(from_proxy(), **options) == "192.0.2.7"
    assert request_client.request_is_https(from_proxy())
    direct = SimpleNamespace(headers={"x-real-ip": "198.51.100.11"},
                             client=SimpleNamespace(host="172.25.0.4"))
    assert request_client.request_client_ip(direct, **options) == "198.51.100.11"
