from datetime import datetime, timezone
from types import SimpleNamespace

from app.models import Camera, SystemSettings, User
from app.routers.cameras import refresh_camera_preview
from app.schemas.ai_recording import RecordingSignal
from app.services import ai_recording
from recorder_core.event_recording import Decision
from recorder_core.group_recording import GroupWindow, group_buffer_policy, group_config, source_activity

from test_ai_recording_foundation import env


def mark(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat()


def policy(**overrides):
    return {"enabled":True, "prebuffer_seconds":20, "postrecord_minutes":2, "revision":3,
            "changed_at":mark(1_000), **overrides}


def test_group_opens_once_keeps_first_anchor_and_extends_from_either_source():
    current, state = group_config(policy()), GroupWindow()
    state.reconcile(current, [990,1008,1010], now=1011, clock=15, boot=1005)
    assert state.active(15) and state.started_at == 1008 and state.until == 1130
    state.reconcile(current, [1010,1080], now=1082, clock=86, boot=1005)
    assert state.started_at == 1008 and state.until == 1200 and state.extended
    assert state.decision(Decision("emergency","failed"), 86).request == "emergency"
    assert state.decision(None, 86).request == "group"
    assert state.decision(None, 206).request is None
    state.reconcile(current, [1205], now=1206, clock=210, boot=1005)
    assert state.started_at == 1205 and state.until == 1325
    state.reconcile(None, [1206], now=1207, clock=211, boot=1005)
    assert not state.active(211)


def test_receivers_must_be_current_and_paused_camera_must_not_trigger():
    row = SimpleNamespace(enabled=True, deleted_at=None, status="idle", protocol="onvif", events_enabled=True,
                          event_receiver_current=True, recording_policy={"revision":2},
                          recording_signal_state={"source":"camera", "policy_revision":2, "source_generation":"gen",
                            "channel":{"generation":"gen","policy_revision":2}, "source_confirmed":True,
                            "last_activity_at":mark(1050), "recording_cutoff_at":mark(1040)})
    assert source_activity(row,None,1060) == 1050
    assert source_activity(row,SimpleNamespace(activity=1051),1060) == 1051
    row.event_receiver_current = False
    assert source_activity(row,None,1060) is None
    row.enabled = False
    assert source_activity(row,SimpleNamespace(activity=1051),1060) is None
    assert group_config(policy(changed_at=None)) is None
    assert group_config(policy(prebuffer_seconds=True)) is None


def test_group_has_one_budget_without_changing_camera_policy():
    native={"profile":"balanced","prebuffer_seconds":18,"revision":2}
    assert group_buffer_policy(native,0,ai=True)["profile"] == "balanced"
    assert group_buffer_policy(native,0,ai=False)["profile"] == "economical"
    assert group_buffer_policy({"profile":"economical"},30,ai=False)["profile"] == "full_quality"
    assert native["prebuffer_seconds"] == 18


def test_global_settings_default_off_and_rbac_without_policy_changes(env):
    client, factory=env
    assert client.get("/ai-recording/group").json()=={"enabled":False,"prebuffer_seconds":0,"postrecord_minutes":1,"revision":0}
    payload={"expected_revision":0,"enabled":True,"prebuffer_seconds":15,"postrecord_minutes":2}
    saved=client.put("/ai-recording/group",json=payload)
    assert saved.status_code==200 and saved.json()["revision"]==1
    assert client.put("/ai-recording/group",json=payload).status_code==409
    assert client.put("/ai-recording/group",json={**payload,"expected_revision":1,"postrecord_minutes":6}).status_code==422
    with factory() as db:
        assert db.get(Camera,1).recording_policy is None and not db.get(Camera,1).enabled
        assert db.get(SystemSettings,1).group_recording["enabled"]
        db.get(User,1).role="operator"
        db.commit()
    assert client.get("/ai-recording/group").status_code==403
    assert client.put("/ai-recording/group",json=payload).status_code==403


def test_continuous_source_only_creates_group_evidence_when_armed(env):
    client, factory=env
    at=datetime.now(timezone.utc)
    pulse=RecordingSignal(source="camera",source_generation="test-current",identity="a"*64,kind="motion",
                          active=True,occurred_at=at)
    with factory() as db:
        db.get(Camera,1).enabled=True
        db.commit()
        assert not ai_recording.observe_recording_signal(db,1,pulse,received=at)
    assert client.put("/ai-recording/group",json={"expected_revision":0,"enabled":True}).status_code==200
    with factory() as db:
        assert ai_recording.observe_recording_signal(db,1,pulse,received=datetime.now(timezone.utc))
        db.commit()
        assert db.get(Camera,1).recording_policy is None
        assert db.get(Camera,1).recording_signal_state["last_activity_at"]


def test_preview_success_and_failure_touch_only_the_jpeg(env, tmp_path, monkeypatch):
    from fastapi import HTTPException
    import pytest
    from app.routers import cameras as routes

    _, factory=env
    output=tmp_path/"previews"/"1.jpg"
    output.parent.mkdir()
    output.write_bytes(b"previous")
    fake=SimpleNamespace(camera_preview_path=lambda _id:output)
    monkeypatch.setattr(routes,"settings",fake)
    monkeypatch.setattr(routes,"ensure_static_preview_permissions",lambda *_a,**_kw:None)
    with factory() as db:
        camera=db.get(Camera,1)
        camera.rtsp_main_url="rtsp://192.0.2.2/stored"
        db.commit()
        updated_at=camera.updated_at
        def invalid(_url,_transport,path):
            path.write_bytes(b"partial")
            return False
        monkeypatch.setattr(routes,"capture_camera_preview",invalid)
        with pytest.raises(HTTPException,match="camera_preview_unavailable"):
            refresh_camera_preview(1,db=db,actor=None)
        assert output.read_bytes()==b"previous"
        def valid(url,_transport,path):
            assert url=="rtsp://192.0.2.2/stored"
            path.write_bytes(b"\xff\xd8new\xff\xd9")
            return True
        monkeypatch.setattr(routes,"capture_camera_preview",valid)
        assert refresh_camera_preview(1,db=db,actor=None)=={"status":"updated"}
        assert output.read_bytes()==b"\xff\xd8new\xff\xd9" and list(output.parent.iterdir())==[output]
        assert db.get(Camera,1).updated_at==updated_at and not db.get(Camera,1).enabled
def test_shared_window_keeps_the_origin_only_until_the_next_episode():
    config, window = group_config(policy()), GroupWindow()
    window.reconcile(config, [1008, 1010], now=1012, clock=12, boot=1000,
                     sources={1008: (4, "camera"), 1010: (2, "ai")})
    assert (window.started_at, window.started_source) == (1008, (4, "camera"))
    window.reconcile(config, [1210], now=1212, clock=212, boot=1000, sources={1210: (2, "ai")})
    assert (window.started_at, window.started_source) == (1210, (2, "ai"))
    window.reconcile(None, [], now=1215, clock=215, boot=1000)
    assert window.started_source is None
