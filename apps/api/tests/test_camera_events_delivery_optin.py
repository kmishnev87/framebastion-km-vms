"""Wire-format regression and explicit receiving, without physical camera writes."""
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from types import SimpleNamespace
import time
from unittest.mock import Mock

from lxml import etree
import pytest
from fastapi import Request
from pydantic import ValidationError
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from zeep import Client, Settings
from zeep.transports import Transport
from requests import Response

from app.models.camera import Camera
from app.models.audit_event import AuditEvent
from app.models.system_settings import SystemSettings
from app.models.user import User
from app.routers import cameras as camera_routes
from app.schemas.camera import CameraCreate, CameraUpdate
from app.services import camera_event_settings as choices
from app.services import camera_events_worker as worker
from app.services import ai_camera_view, camera_events as history, camera_event_frames
from app.services import onvif_events as ov
from app.services.camera_event_clock import ReplyClock
from app.services.camera_event_frame_work import ARCHIVE, FAST_CAPTURE_SECONDS, archive_frame_id
from app.services.schema_migrations import _stage172_event_receiving_apply, STAGE172_EVENT_RECEIVING_MIGRATION
from test_camera_events_stage172 import notification
from test_stage11_retention_automation import db


def wire_response(topic="vendor:RuleEngine/CellMotionDetector/Motion", *, active="true", initialized=False, count=1):
    envelope = etree.Element("{http://www.w3.org/2003/05/soap-envelope}Envelope")
    body = etree.SubElement(envelope, "{http://www.w3.org/2003/05/soap-envelope}Body")
    response = etree.SubElement(body, f"{{{ov.EVENT_NS}}}PullMessagesResponse")
    for name in ("CurrentTime", "TerminationTime"):
        etree.SubElement(response, f"{{{ov.EVENT_NS}}}{name}").text = datetime.now(timezone.utc).isoformat()
    for _ in range(count):
        item = etree.SubElement(response, f"{{{ov.NOTIFICATION_NS}}}NotificationMessage")
        etree.SubElement(item, f"{{{ov.NOTIFICATION_NS}}}Topic", Dialect="http://www.onvif.org/ver10/tev/topicExpression/ConcreteSet").text = topic
        message = etree.SubElement(item, f"{{{ov.NOTIFICATION_NS}}}Message")
        message.append(notification(active=active, initialized=initialized)["Message"]["_value_1"])
    return envelope


def capture(envelope):
    plugin = ov.PullMessagesEnvelope()
    plugin.ingress(envelope, {}, SimpleNamespace(name="PullMessages"))
    return plugin.notifications


@pytest.mark.parametrize("prefix", ["tns1", "otherManufacturer", "unfamiliarCamera"])
def test_mixed_text_topics_are_preserved_without_any_vendor_switch(prefix):
    item = capture(wire_response(f"{prefix}:RuleEngine/CellMotionDetector/Motion"))[0]
    parsed = ov.parse_notification(item)
    assert parsed.kind == "motion" and parsed.active is True
    assert parsed.topic == "RuleEngine/CellMotionDetector/Motion"
    assert parsed.source == {"VideoSourceConfigurationToken": "lens1"}


def test_real_zeep_wsdl_loses_mixed_text_but_request_plugin_keeps_it(monkeypatch):
    payload = etree.tostring(wire_response())
    transport = Transport()
    def reply(*args, **kwargs):
        response = Response(); response.status_code = 200
        response.headers["Content-Type"] = "application/soap+xml; charset=utf-8"
        response._content = payload
        return response
    monkeypatch.setattr(transport, "post", reply)
    recorder = ov.PullMessagesEnvelope()
    client = Client(str(Path(ov.sdk.wsdl_dir()) / "events.wsdl"), transport=transport,
                    settings=Settings(strict=False, forbid_dtd=True, forbid_entities=True, forbid_external=True), plugins=[recorder])
    proxy = client.create_service(f"{{{ov.EVENT_NS}}}PullPointSubscriptionBinding", "http://192.0.2.1/onvif/pull")
    result = proxy.PullMessages(Timeout="PT1S", MessageLimit=10)
    assert ov.attr(ov.attr(result.NotificationMessage[0], "Topic"), "_value_1") is None
    assert ov.parse_notification(recorder.notifications[0]).kind == "motion"


def test_device_client_consumes_preserved_envelope_not_lossy_typed_topic():
    client = object.__new__(ov.DeviceClient)
    client.subscription = "http://192.0.2.1/onvif/pull"
    client.references = []; client.renew_at = float("inf"); client.expires_at = time.monotonic() + 300
    client.transport = SimpleNamespace(settings=lambda **kwargs: nullcontext())
    class Proxy:
        _client = SimpleNamespace(plugins=[])
        def PullMessages(self, **kwargs):
            for plugin in self._client.plugins:
                plugin.ingress(wire_response(), {}, SimpleNamespace(name="PullMessages"))
            return SimpleNamespace(CurrentTime=datetime.now(timezone.utc) - timedelta(seconds=5),
                                   NotificationMessage=[{"Topic": {"_value_1": None}}])
    client.service = lambda *args, **kwargs: Proxy()
    assert ov.parse_notification(client.pull()[0]).active is True
    assert client.frame_clock.offset.total_seconds() == pytest.approx(5, abs=.5)


def test_corrected_history_and_frame_agree_and_preserve_raw_clock(db, monkeypatch):
    camera = Camera(id=7, name="Panorama", storage_folder_name="panorama", host="192.0.2.1", port=80,
        protocol="onvif", enabled=True, events_enabled=True,
        recording_policy={"schema_version": 1, "revision": 1, "mode": "events", "source": "camera",
                          "profile": "full_quality", "prebuffer_seconds": 8, "postrecord_minutes": 1,
                          "event_kinds": ["motion"]})
    db.add_all([camera, SystemSettings(system_initialized=True)])
    db.commit()
    received = datetime.now(timezone.utc)
    raw = received - timedelta(seconds=5.6)
    signal = ov.parse_notification(notification(stamp=raw.isoformat()), received.replace(tzinfo=None),
                                   frame_clock=ReplyClock(received, timedelta(seconds=5), 0))
    lane = {"id": camera.id, "name": camera.name, "revision": worker.camera_receiving_revision(camera)}
    queue = Mock()
    monkeypatch.setattr(history, "now_utc", lambda: received.replace(tzinfo=None))
    monkeypatch.setattr(camera_event_frames, "queue_frame", queue)
    identifier = history.record_signal(db, {"device_id": "fixture", "cameras": [lane]}, lane, signal)
    assert identifier
    queued = received - timedelta(seconds=.6)
    queue.assert_called_once_with(lane["id"], identifier, lane["revision"], queued,
                                  received.replace(tzinfo=None))
    row = history.event_query(db).one()
    assert row.event_metadata["occurred_at"] == queued.isoformat()
    assert row.event_metadata["camera_at"] == raw.isoformat()
    assert row.created_at == received.replace(tzinfo=None)
    # The fast queue callback didn't run capture at all; the same transaction
    # already persisted the exact archive target and the receiver revision.
    job = db.query(AuditEvent).filter_by(event_type=ARCHIVE).one()
    assert job.id == archive_frame_id(identifier) and job.target_id == identifier
    assert job.created_at == row.created_at + timedelta(seconds=FAST_CAPTURE_SECONDS)
    assert job.event_metadata["occurred"] == queued.isoformat()
    assert job.event_metadata["revision"] == lane["revision"]


def test_empty_pull_bounded_messages_and_initialization_are_not_fake_alarms():
    assert capture(wire_response(count=0)) == []
    assert len(capture(wire_response(count=ov.MAX_MESSAGES + 1))) == ov.MAX_MESSAGES
    parsed = ov.parse_notification(capture(wire_response(initialized=True))[0])
    assert parsed.initialized and parsed.active is True


def test_false_human_flag_does_not_hide_a_true_vehicle_alarm():
    message = notification(active=None)
    data = message["Message"]["_value_1"].find("{http://www.onvif.org/ver10/schema}Data")
    for key, value in (("IsHuman", "false"), ("IsVehicle", "true")):
        etree.SubElement(data, "{http://www.onvif.org/ver10/schema}SimpleItem", Name=key, Value=value)
    result = ov.parse_notification(message)
    assert result.kind == "vehicle" and result.active is True


def test_topics_are_relative_to_topic_set_not_soap_envelope():
    root = etree.fromstring(b'<Envelope><Body><TopicSet xmlns:w="http://docs.oasis-open.org/wsn/t-1"><RuleEngine><CellMotionDetector><Motion w:topic="true"/></CellMotionDetector></RuleEngine></TopicSet></Body></Envelope>')
    client = object.__new__(ov.DeviceClient); client._topics = None; client.onvif_path = None
    client.cam = SimpleNamespace(xaddrs={ov.EVENT_NS: "http://192.0.2.1/events"})
    client.service = lambda *args: SimpleNamespace(GetEventProperties=lambda: {"TopicSet": list(root.find(".//TopicSet"))})
    assert client.topics() == ["RuleEngine/CellMotionDetector/Motion"]


def test_channel_fallback_runs_the_complete_soap_subscription_on_the_configured_device():
    from test_wave3_onvif_transport import _device, _reply, _services, _soap

    events_path = "/onvif/events?channel=2"
    pull_path = "/onvif/pull?channel=2&subscription=fixture"
    initial = "2026-01-01T01:00:00Z"
    expiry = "2026-01-01T01:02:00Z"
    notification_ns = ov.NOTIFICATION_NS

    def respond(request):
        action = request.headers.get("Content-Type", "")
        config = '<tds:Capabilities><tt:Events><tt:XAddr>http://private-camera.test:8181/onvif/events?channel=2</tt:XAddr><tt:WSPullPointSupport>true</tt:WSPullPointSupport></tt:Events></tds:Capabilities>'
        if "GetServices" in action:
            body = _services(ov.EVENT_NS, f"http://127.0.0.1:{request.server.server_port}/onvif/events")
        elif "GetCapabilities" in action:
            body = f"<tds:GetCapabilitiesResponse>{config}</tds:GetCapabilitiesResponse>"
        elif request.path == events_path and "GetEventProperties" in action:
            body = "<tev:GetEventPropertiesResponse/>"
        elif request.path == events_path and "GetServiceCapabilities" in action:
            body = '<tev:GetServiceCapabilitiesResponse><tev:Capabilities WSPullPointSupport="true"/></tev:GetServiceCapabilitiesResponse>'
        elif request.path == events_path and "CreatePullPointSubscription" in action:
            body = (f'<tev:CreatePullPointSubscriptionResponse xmlns:wsnt="{notification_ns}">'
                    '<tev:SubscriptionReference><wsa:Address xmlns:wsa="http://www.w3.org/2005/08/addressing">'
                    'http://private-camera.test:8282/onvif/pull?channel=2&amp;subscription=fixture'
                    '</wsa:Address></tev:SubscriptionReference>'
                    f'<wsnt:CurrentTime>{initial}</wsnt:CurrentTime><wsnt:TerminationTime>{expiry}</wsnt:TerminationTime>'
                    '</tev:CreatePullPointSubscriptionResponse>')
        elif request.path == pull_path and "Renew" in action:
            body = (f'<wsnt:RenewResponse xmlns:wsnt="{notification_ns}">'
                    f'<wsnt:TerminationTime>{expiry}</wsnt:TerminationTime><wsnt:CurrentTime>{initial}</wsnt:CurrentTime>'
                    '</wsnt:RenewResponse>')
        elif request.path == pull_path and "PullMessages" in action:
            return _reply(request, etree.tostring(wire_response()), Content_Type="application/soap+xml")
        elif request.path == pull_path and "Unsubscribe" in action:
            body = f'<wsnt:UnsubscribeResponse xmlns:wsnt="{notification_ns}"/>'
        else:
            return _reply(request, status=404)
        _reply(request, _soap(body), Content_Type="application/soap+xml")

    with _device(respond) as (origin, seen):
        client = ov.DeviceClient("127.0.0.1", int(origin.rsplit(":", 1)[-1]), "", "")
        try:
            assert client.event_capabilities()["supported"] is True
            assert [path for path, _, body in seen if b"GetEventProperties" in body] == ["/onvif/events", events_path]
            assert not any(b"CreatePullPointSubscription" in body for _, _, body in seen)
            client.subscribe()
            assert client.subscription == origin + pull_path
            client.renew_at = 0
            assert ov.parse_notification(client.pull()[0]).kind == "motion"
        finally:
            client.close()
        assert [path for path, _, body in seen if any(op in body for op in (b"Renew", b"PullMessages", b"Unsubscribe"))] == [pull_path] * 3


@pytest.mark.parametrize("support", [True, False, None])
def test_capability_read_never_subscribes_or_guesses_by_manufacturer(support):
    client = object.__new__(ov.DeviceClient)
    client.topics = lambda: ["RuleEngine/CellMotionDetector/Motion"]
    client.service = lambda *args: SimpleNamespace(GetServiceCapabilities=lambda: {"Capabilities": {"WSPullPointSupport": support}})
    client.cam = SimpleNamespace(devicemgmt=SimpleNamespace(GetCapabilities=lambda _: {"Events": {"WSPullPointSupport": support}}))
    client.subscribe = Mock(side_effect=AssertionError("must not subscribe"))
    assert client.event_capabilities()["supported"] is support
    client.subscribe.assert_not_called()


def test_timeout_is_unknown_not_a_permanent_unsupported_verdict(monkeypatch):
    monkeypatch.setattr(choices, "DeviceClient", Mock(side_effect=TimeoutError))
    assert choices.read_event_capabilities(host="192.0.2.1", port=80, username="test", password="test")["supported"] is None
    with pytest.raises(Exception) as error:
        choices.validate_event_receiving(True, {"protocol": "onvif"})
    assert error.value.status_code == 409


@pytest.mark.parametrize("bad", [None, "false", 0, 1])
def test_receiving_choice_requires_an_explicit_boolean(bad):
    with pytest.raises(ValidationError):
        CameraUpdate(events_enabled=bad)


def test_new_cameras_default_off_and_partial_update_does_not_reset_it():
    assert not CameraCreate(name="Front", host="192.0.2.1", port=80, protocol="onvif").events_enabled
    assert "events_enabled" not in CameraUpdate(name="Renamed").model_dump(exclude_unset=True)


def test_additive_migration_preserves_existing_rows_and_defaults_off():
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE cameras (id INTEGER PRIMARY KEY, name VARCHAR(255))"))
            connection.execute(text("INSERT INTO cameras VALUES (1,'Preserved')"))
        from sqlalchemy.orm import Session
        with Session(engine) as session:
            assert _stage172_event_receiving_apply(session)["column_added"]
            assert not _stage172_event_receiving_apply(session)["column_added"]
            assert session.execute(text("SELECT id,name,events_enabled FROM cameras")).one() == (1, "Preserved", 0)
        assert STAGE172_EVENT_RECEIVING_MIGRATION.runtime_compatibility_floor == 10
    finally:
        engine.dispose()


def test_groups_default_off_share_subscription_and_keep_disabled_lens_identity(db, monkeypatch):
    db.add(SystemSettings(system_initialized=True))
    for identifier in (1, 2):
        db.add(Camera(id=identifier, name=f"Lens {identifier}", storage_folder_name=f"lens{identifier}",
                      host="192.0.2.1", port=80, protocol="onvif", username="test", password_encrypted="cipher",
                      onvif_profile_token=f"p{identifier}", enabled=True))
    db.commit()
    class Scope:
        def __enter__(self): return db
        def __exit__(self, *args): pass
    monkeypatch.setattr(worker, "SessionLocal", Scope)
    monkeypatch.setattr(worker, "decrypt_text", lambda _: "test-only")
    assert worker.connection_groups() == {}
    db.get(Camera, 1).events_enabled = True
    db.get(Camera, 2).enabled = False
    db.commit()
    group = next(iter(worker.connection_groups().values()))
    assert len(group["cameras"]) == 2
    assert worker.lock_receiving_group(db, group)
    identities = [{"profile": f"p{i}", "source": f"s{i}", "configuration": f"s{i}", "analytics": ""} for i in (1, 2)]
    for source, allowed in (("s1", True), ("s2", False), ("unknown", False)):
        signal = ov.parse_notification(notification(source=source))
        assert worker.signal_camera(group, identities, signal)[1] is allowed
    db.get(Camera, 1).events_enabled = False; db.commit()
    assert worker.lock_receiving_group(db, group) is None
    assert worker.connection_groups() == {}


def test_existing_subscription_drops_late_disabled_lens_events_and_keeps_other_lens(db, monkeypatch):
    factory = sessionmaker(db.get_bind(), expire_on_commit=False, autoflush=False)
    db.add(SystemSettings(system_initialized=True))
    actor = User(username="toggle-fixture", role="owner", password_hash="fixture-only")
    db.add(actor)
    for identifier in (1, 2):
        db.add(Camera(id=identifier, name=f"Lens {identifier}", storage_folder_name=f"lens{identifier}",
            host="192.0.2.1", port=80, protocol="onvif", username="test", password_encrypted="cipher",
            onvif_profile_token=f"p{identifier}", enabled=True, events_enabled=True,
            recording_policy={"schema_version": 1, "revision": 3, "mode": "events", "source": "camera",
                              "profile": "economical", "postrecord_minutes": 1}))
    db.commit()
    actor_id = actor.id
    request = Request({"type": "http", "headers": []})
    monkeypatch.setattr(worker, "SessionLocal", factory)
    monkeypatch.setattr(worker, "_stop", Event())
    monkeypatch.setattr(worker, "_states", {})
    monkeypatch.setattr(worker, "_wake", Event())
    monkeypatch.setattr(worker, "decrypt_text", lambda _: "fixture-only")
    monkeypatch.setattr(worker, "check_worker_lease", lambda *a, **kw: None)
    monkeypatch.setattr(worker.Receiver, "_wait_between_pulls", lambda *a: None)
    monkeypatch.setattr(camera_event_frames, "queue_frame", lambda *a, **kw: None)
    identities = [{"profile": f"p{i}", "source": f"s{i}", "configuration": f"s{i}", "analytics": None} for i in (1, 2)]
    monkeypatch.setattr(worker, "profile_identities", lambda _: identities)
    initial = next(iter(worker.connection_groups().values()))
    receiver = worker.Receiver(initial)
    lease = SimpleNamespace(worker_key="fixture-events", owner_instance_id="fixture-owner", fencing_token=1)
    subscribe = Mock()
    previous = {}

    def check_history(session, *, unread_count, lens_counts):
        rows = history.event_query(session).order_by(history.AuditEvent.created_at).all()
        assert [(lens, sum(row.target_id == lens for row in rows)) for lens in ("1", "2")] == lens_counts
        assert history.event_query(session).filter(~history.read_expression(actor_id)).count() == unread_count
        return rows

    class Device:
        batch = 0
        def __init__(self, *_): pass
        def topics(self): return []
        def profiles(self): return []
        def subscribe(self): subscribe()
        def pull(self):
            self.batch += 1
            if self.batch == 1:
                return [notification(source="s1"), notification(source="s2")]
            with factory() as session:
                user = session.get(User, actor_id)
                lens, other = session.get(Camera, 1), session.get(Camera, 2)
                if self.batch == 2:
                    rows = check_history(session, unread_count=2, lens_counts=[("1", 1), ("2", 1)])
                    previous.update(second_seen=other.recording_signal_state["last_activity_at"], policy=lens.recording_policy,
                                    episode=other.recording_signal_state["alert_episode"]["event_id"],
                                    stale=datetime.now(timezone.utc).isoformat())
                    history.mark_read(session, user.id, [rows[1].id])
                    camera_routes.disable_camera(1, request, session, user)
                    assert worker._wake.is_set()
                    assert choices.camera_event_reception_selected(lens) and not choices.camera_event_reception_active(lens)
                    assert "channel" not in lens.recording_signal_state and "observations" not in lens.recording_signal_state
                    shared = next(iter(worker.connection_groups().values()))
                    assert shared["fingerprint"] == initial["fingerprint"]
                    return [notification(source="s1"), notification(source="unknown"), notification(source="s2")]
                if self.batch == 3:
                    check_history(session, unread_count=1, lens_counts=[("1", 1), ("2", 1)])
                    assert other.recording_signal_state["last_activity_at"] > previous["second_seen"]
                    assert other.recording_signal_state["alert_episode"]["event_id"] == previous["episode"]
                    assert worker.receiver_state_for(lens, worker.receiver_states()) == {"status": "disabled"}
                    camera_routes.enable_camera(1, request, session, user)
                    assert lens.recording_policy == previous["policy"] and choices.camera_event_reception_active(lens)
                    return [notification(source="s1", stamp=previous["stale"]), notification(source="s1")]
                check_history(session, unread_count=2, lens_counts=[("1", 2), ("2", 1)])
                camera_routes.disable_camera(1, request, session, user)
                camera_routes.disable_camera(2, request, session, user)
                assert worker.connection_groups() == {}
                return [notification(source="s2")]

    monkeypatch.setattr(worker, "DeviceClient", Device)
    with pytest.raises(worker.ReceivingConfigurationChanged):
        receiver._receive(lease)
    subscribe.assert_called_once()
    assert receiver.client.batch == 4
    with factory() as session:
        check_history(session, unread_count=2, lens_counts=[("1", 2), ("2", 1)])


def test_archive_writer_fence_is_not_a_manual_subscription_disable():
    camera = Camera(protocol="onvif", events_enabled=True, enabled=False, status="storage_switch_paused")
    assert choices.camera_event_reception_active(camera)
    camera.status = "disabled"
    assert not choices.camera_event_reception_active(camera)


def test_spatial_ai_does_not_discover_view_on_disabled_cameras(db, monkeypatch):
    for identifier, enabled in ((1, True), (2, False)):
        db.add(Camera(id=identifier, name=f"Lens {identifier}", storage_folder_name=f"lens{identifier}",
                      host="192.0.2.1", port=80, protocol="onvif", enabled=enabled,
                      recording_policy={"schema_version": 1, "source": "ai",
                          "ai_rules": {"rules": [{"points": [[0.2, 0.2], [0.4, 0.5]]}]}}))
    db.commit()
    monkeypatch.setattr(ai_camera_view, "SessionLocal", sessionmaker(db.get_bind()))
    assert [c.id for c in ai_camera_view._candidates()] == [1]
    db.get(Camera, 2).enabled = True
    db.commit()
    assert [c.id for c in ai_camera_view._candidates()] == [1, 2]


def test_in_flight_pull_with_uncertain_clock_does_not_replay_across_resume():
    after = datetime.now(timezone.utc)
    lens = {"id": 1, "recording_cutoff_at": (after - timedelta(seconds=1)).isoformat()}
    group = {"cameras": [lens]}
    uncertain = SimpleNamespace(clock_uncertain=True, occurred_at=after)
    known = SimpleNamespace(clock_uncertain=False, occurred_at=after)
    started_before = after - timedelta(seconds=2)
    assert not worker.signal_after_pause(group, lens, uncertain, started_before)
    assert worker.signal_after_pause(group, lens, known, started_before)
    assert worker.signal_after_pause(group, lens, uncertain, after)
