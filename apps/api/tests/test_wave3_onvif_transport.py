from contextlib import contextmanager
import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from types import SimpleNamespace

import pytest
import requests

from app.core.config import settings
from app.services import ai_camera_view, onvif_events, onvif_ptz
from app.services import onvif_service as camera
from app.services import onvif_transport as transport


@contextmanager
def _device(respond):
    seen = []

    class Device(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            seen.append((self.path, self.headers.get("Authorization", "").partition(" ")[0], body))
            respond(self)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Device) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", seen
        finally:
            server.shutdown()
            thread.join(1)


def _reply(request, body=b"", status=200, **headers):
    request.send_response(status)
    for name, value in headers.items():
        request.send_header(name.replace("_", "-"), value)
    request.send_header("Content-Length", str(len(body)))
    request.end_headers()
    if body:
        request.wfile.write(body)


def _soap(body):
    return ('<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
            'xmlns:tds="http://www.onvif.org/ver10/device/wsdl" xmlns:tt="http://www.onvif.org/ver10/schema" '
            'xmlns:trt="http://www.onvif.org/ver10/media/wsdl" xmlns:tev="http://www.onvif.org/ver10/events/wsdl">'
            f'<s:Body>{body}</s:Body></s:Envelope>').encode()


def _services(namespace, address):
    return ('<tds:GetServicesResponse><tds:Service>'
            f'<tds:Namespace>{namespace}</tds:Namespace><tds:XAddr>{address}</tds:XAddr>'
            '<tds:Version><tt:Major>2</tt:Major><tt:Minor>0</tt:Minor></tds:Version>'
            '</tds:Service></tds:GetServicesResponse>')


def test_same_device_digest_and_service_operations_use_the_bounded_session():
    def respond(request):
        if request.headers.get("Authorization", "").startswith("Digest "):
            _reply(request, b"<Response/>", Content_Type="application/soap+xml")
        else:
            _reply(request, status=401, WWW_Authenticate='Digest realm="fixture", nonce="fixture", qop="auth"')

    with _device(respond) as (address, seen), transport.CameraHttpSession("127.0.0.1", "test", "fixture") as session:
        adapter = transport.CameraTransport(session=session, wsdl_root=camera.wsdl_dir())
        first = adapter.post(f"{address}/device", b"<Request/>", {})
        next_reply = adapter.post(f"{address}/media", b"<Media/>", {})
        assert first.content == next_reply.content == b"<Response/>"
        assert seen == [("/device", "", b"<Request/>"), ("/device", "Digest", b"<Request/>"),
                        ("/media", "Digest", b"<Media/>")]


def test_http_redirect_is_declined_even_on_the_configured_device():
    with _device(lambda request: _reply(request, status=307, Location="/another-service")) as (address, seen):
        with transport.CameraHttpSession("127.0.0.1", "", "") as session:
            with pytest.raises(transport.CameraResponseError, match="onvif_http_redirect_refused"):
                session.post(f"{address}/device", data=b"<Request/>")
        assert [path for path, *_ in seen] == ["/device"]


def test_cross_device_address_is_rejected_before_starting_network_io(monkeypatch):
    def should_not_run():
        pytest.fail("a different camera origin must not reach the transport")

    monkeypatch.setattr(transport, "_camera_loop", should_not_run)
    with transport.CameraHttpSession("camera.test", "", "") as session:
        with pytest.raises(transport.CameraResponseError, match="invalid_onvif_endpoint"):
            session.post("http://different-camera.test/device", data=b"<Request/>")


@pytest.mark.parametrize("limit,accepted", [(64, False), (256, True)])
def test_limit_is_applied_to_decoded_soap_bytes(limit, accepted):
    body = b"<Response>" + b"x" * 128 + b"</Response>"
    with _device(lambda request: _reply(request, gzip.compress(body), Content_Encoding="gzip")) as (address, _):
        with transport.CameraHttpSession("127.0.0.1", "", "") as session:
            if accepted:
                assert session.post(f"{address}/device", max_bytes=limit).content == body
            else:
                with pytest.raises(transport.CameraResponseError, match="onvif_response_too_large"):
                    session.post(f"{address}/device", max_bytes=limit)


def test_deadline_also_covers_waiting_for_headers():
    released = Event()
    with _device(lambda request: released.wait(1)) as (address, _):
        try:
            with transport.CameraHttpSession("127.0.0.1", "", "") as session:
                with pytest.raises(requests.Timeout, match="onvif_response_timeout"):
                    session.post(f"{address}/device", timeout=0.05)
        finally:
            released.set()


def test_bundled_device_media_and_events_wsdl_load_offline(monkeypatch):
    def should_not_run():
        pytest.fail("loading bundled WSDL must not open a network connection")

    monkeypatch.setattr(transport, "_camera_loop", should_not_run)
    device = camera.ONVIFCamera("camera.test", 8080, "", "", camera.wsdl_dir())
    assert device.devicemgmt is not None
    camera._set_media_xaddr(device, "http://camera.test:8080/onvif/media_service")
    device.xaddrs["http://www.onvif.org/ver10/events/wsdl"] = "http://camera.test:8080/onvif/event_service"
    assert device.create_media_service() is not None
    assert device.create_onvif_service("events") is not None


@pytest.mark.parametrize("ptz_from", ["services", "capabilities", "absent"])
def test_optional_invalid_ptz_does_not_hide_valid_camera_services(monkeypatch, ptz_from):
    host = "fixture-camera.test"
    address = f"http://{host}:8123"
    ptz_ns = "http://www.onvif.org/ver20/ptz/wsdl"
    faulty = SimpleNamespace(Namespace=ptz_ns, XAddr="not-configured")
    mock = SimpleNamespace(xaddrs={}, devicemgmt=SimpleNamespace(
        GetServices=lambda _: [faulty] if ptz_from == "services" else [],
        GetCapabilities=lambda _: SimpleNamespace(
            PTZ=faulty if ptz_from == "capabilities" else None,
            Imaging=SimpleNamespace(XAddr=address + "/imaging"),
            Events=SimpleNamespace(XAddr=address + "/events"),
            Media=SimpleNamespace(XAddr=address + "/vendor/media"),
        ),
    ))
    monkeypatch.setattr(camera, "ONVIFCamera", lambda *_, **__: mock)
    device, media = camera._prepare_camera(host, 8123, "", "")
    assert ptz_ns not in device.xaddrs
    assert device.xaddrs["http://www.onvif.org/ver20/imaging/wsdl"] == address + "/imaging"
    assert device.xaddrs["http://www.onvif.org/ver10/events/wsdl"] == address + "/events"
    assert media[0] == address + "/vendor/media"


@pytest.mark.parametrize("reported_caps,profile_kind", [("empty", None), ("empty_section", None),
    ("invalid", None), ("valid", "fixed"), ("device_only", "ptz")])
def test_ptz_lens_type_depends_on_its_media_profile(tmp_path, monkeypatch, reported_caps, profile_kind):
    def respond(request):
        base = f"http://127.0.0.1:{request.server.server_port}"
        action = request.headers.get("Content-Type", "")
        if "GetServices" in action:
            body = _services(camera.MEDIA1_NS, base + "/onvif/media")
        elif "GetCapabilities" in action:
            media = ""
            if reported_caps == "empty_section":
                media = "<tt:Media/>"
            elif reported_caps in ("valid", "invalid"):
                media_url = base + "/onvif/media" if reported_caps == "valid" else "not-an-onvif-address"
                media = f"<tt:Media><tt:XAddr>{media_url}</tt:XAddr></tt:Media>"
            elif reported_caps == "device_only":
                media = f"<tt:Device><tt:XAddr>{base}/onvif/device_service</tt:XAddr></tt:Device>"
            body = f"<tds:GetCapabilitiesResponse><tds:Capabilities>{media}</tds:Capabilities></tds:GetCapabilitiesResponse>"
        elif "GetProfiles" in action and request.path == "/onvif/media":
            profile = ""
            if profile_kind:
                ptz = ('<tt:PTZConfiguration token="movement"><tt:Name>Movement</tt:Name>'
                       '<tt:UseCount>1</tt:UseCount><tt:NodeToken>moving-node</tt:NodeToken></tt:PTZConfiguration>'
                       if profile_kind == "ptz" else "")
                profile = ('<trt:Profiles token="main"><tt:Name>Main</tt:Name>'
                           '<tt:VideoSourceConfiguration token="camera-source"><tt:Name>Source</tt:Name>'
                           '<tt:UseCount>1</tt:UseCount><tt:SourceToken>lens</tt:SourceToken>'
                           '<tt:Bounds x="0" y="0" width="640" height="480"/></tt:VideoSourceConfiguration>'
                           f'{ptz}</trt:Profiles>')
            body = f"<trt:GetProfilesResponse>{profile}</trt:GetProfilesResponse>"
        else:
            return _reply(request, status=404)
        _reply(request, _soap(body), Content_Type="application/soap+xml")

    monkeypatch.setattr(settings, "storage_previews", str(tmp_path))
    onvif_ptz.reset_runtime_cache()
    with _device(respond) as (address, seen):
        port = int(address.rsplit(":", 1)[1])
        device = SimpleNamespace(id=81, protocol="onvif", host="127.0.0.1", port=port)
        result = onvif_ptz.capabilities(host=device.host, port=port, username="", password="", include_area_zoom=False)
        assert b"GetCapabilities" in seen[1][2]
        assert result["supported"] is (False if profile_kind == "fixed" else None)
        assert result["view_kind"] == profile_kind
        assert sum(b"GetProfiles" in soap for _, _, soap in seen) == 1
        assert ai_camera_view.remember(device, result) is (profile_kind is not None)
        assert ai_camera_view.view_kind(device) == (profile_kind or "unknown")


def test_media1_profiles_are_reused_only_inside_one_operation(monkeypatch):
    from types import SimpleNamespace as NS

    requests = []
    media = NS(GetProfiles=lambda: requests.append("profiles") or [NS(token=f"profile-{len(requests)}")])
    fixed = NS(create_media_service=lambda: media, devicemgmt=NS(GetDeviceInformation=lambda: NS()))
    endpoint = "http://camera.invalid/onvif/media"
    monkeypatch.setattr(camera, "_prepare_camera", lambda *_: (fixed, [endpoint]))
    monkeypatch.setattr(camera, "_set_media_xaddr", lambda *_: None)
    monkeypatch.setattr(camera, "_try_force_service_address", lambda *_: None)
    monkeypatch.setattr(camera, "_profile_to_dict", lambda profile, *a, **kw: {
        "token": profile.token, "video_source_token": "lens", "rtsp_ready": True,
    })

    first = camera.fetch_onvif_profiles("camera.invalid", 80, "", "")
    assert [item["token"] for item in first["profiles"]] == ["profile-1"]
    assert requests == ["profiles"]
    second = camera.probe_onvif_device("camera.invalid")
    assert [item["token"] for item in second["profiles"]] == ["profile-2"]
    assert requests == ["profiles", "profiles"]


@pytest.mark.parametrize("advertised_in", ["services", "all_capabilities", "events_capabilities"])
@pytest.mark.parametrize("relative", [False, True])
def test_first_events_request_keeps_same_device_channel(advertised_in, relative):
    def respond(request):
        target = "/onvif/events?channel=2"
        advertised = target if relative else f"http://127.0.0.1:{request.server.server_port}{target}"
        action = request.headers.get("Content-Type", "")
        if "GetServices" in action:
            body = (_services(camera.EVENT_NS, advertised) if advertised_in == "services"
                    else "<tds:GetServicesResponse/>")
        elif "GetCapabilities" in action:
            expose = advertised_in == "all_capabilities" or (
                advertised_in == "events_capabilities" and b">Events<" in seen[-1][2])
            events = f"<tt:Events><tt:XAddr>{advertised}</tt:XAddr></tt:Events>" if expose else ""
            body = f"<tds:GetCapabilitiesResponse><tds:Capabilities>{events}</tds:Capabilities></tds:GetCapabilitiesResponse>"
        elif "GetEventProperties" in action and request.path == target:
            body = "<tev:GetEventPropertiesResponse/>"
        else:
            return _reply(request, status=404)
        _reply(request, _soap(body), Content_Type="application/soap+xml")

    with _device(respond) as (address, seen):
        client = onvif_events.DeviceClient("127.0.0.1", int(address.rsplit(":", 1)[1]), "", "")
        try:
            assert client.topics() == []
            assert seen[-1][0] == "/onvif/events?channel=2"
            assert b"GetEventProperties" in seen[-1][2]
        finally:
            client.close()


def test_nat_event_alias_keeps_the_parameter_not_the_advertised_authority():
    assert camera._events_xaddr("http://fixture-camera.test:8123/onvif/events?channel=2",
                                "fixture-camera.test", 80) == "http://fixture-camera.test:8123/onvif/events?channel=2"
    assert camera._events_xaddr("http://camera-private.test:8123/onvif/events?channel=2",
                                "fixture-camera.test", 80) == "http://fixture-camera.test:80/onvif/events?channel=2"


@pytest.mark.parametrize("first_status", [200, 404, 401, 307])
def test_events_advertisements_retry_only_when_the_first_binding_does_not_serve_events(first_status):
    def respond(request):
        base = f"http://127.0.0.1:{request.server.server_port}"
        action = request.headers.get("Content-Type", "")
        if "GetServices" in action:
            body = _services(camera.EVENT_NS, base + "/onvif/events")
        elif "GetCapabilities" in action:
            # Alias is only advertised; the client must not connect to it.
            body = ('<tds:GetCapabilitiesResponse><tds:Capabilities><tt:Events>'
                    '<tt:XAddr>http://camera-private.test:8124/onvif/events?channel=2</tt:XAddr>'
                    '</tt:Events></tds:Capabilities></tds:GetCapabilitiesResponse>')
        elif "GetEventProperties" in action:
            if request.path == "/onvif/events" and first_status != 200:
                return _reply(request, status=first_status, Location="/onvif/events?channel=2")
            body = "<tev:GetEventPropertiesResponse/>"
        else:
            return _reply(request, status=404)
        _reply(request, _soap(body), Content_Type="application/soap+xml")

    with _device(respond) as (address, seen):
        client = onvif_events.DeviceClient("127.0.0.1", int(address.rsplit(":", 1)[1]), "", "")
        try:
            if first_status in (200, 404):
                assert client.topics() == []
            else:
                with pytest.raises((onvif_events.TransportError, transport.CameraResponseError)):
                    client.topics()
            requests = [path for path, *_ in seen if path.startswith("/onvif/events")]
            assert requests == (["/onvif/events", "/onvif/events?channel=2"] if first_status == 404 else ["/onvif/events"])
        finally:
            client.close()


def test_event_scope_does_not_switch_an_explicit_channel_or_preempt_a_shared_address():
    base = "http://fixture-camera.test:80/onvif/events"
    two, three = (base + "?channel=" + number for number in ("2", "3"))
    assert onvif_events._event_address_order([base, two], None) == [base, two]
    assert onvif_events._event_address_order([two, three], None) == [two]
    assert onvif_events._event_address_order([base, two, three], None) == [base]
    assert onvif_events._event_address_order([base, two, three], "/onvif/device_service?channel=3") == [three, base]


def test_shutdown_closes_open_http_connections_and_allows_new_runtime():
    with _device(lambda request: _reply(request, b"<Response/>")) as (address, _):
        with transport.CameraHttpSession("127.0.0.1", "", "") as session:
            try:
                assert session.post(address + "/device").content == b"<Response/>"
                loop, connector = transport._loop, transport._connector
                transport.stop_camera_http_transport()
                assert loop.is_closed() and connector.closed
                assert session.post(address + "/device").content == b"<Response/>"
                assert transport._loop is not loop
            finally:
                transport.stop_camera_http_transport()
